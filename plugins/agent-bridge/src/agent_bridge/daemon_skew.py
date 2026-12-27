"""Daemon version/protocol skew detection and remediation messaging."""

from __future__ import annotations

import contextlib
import json
import os
import re
import urllib.parse
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_IN_STATUS_HEALTH_PROBE: ContextVar[bool] = ContextVar(
    "_IN_STATUS_HEALTH_PROBE", default=False,
)


@contextlib.contextmanager
def status_health_probe() -> Iterator[None]:
    """Allow top-level status commands to inspect /health before protocol refusal."""
    token = _IN_STATUS_HEALTH_PROBE.set(True)
    try:
        yield
    finally:
        _IN_STATUS_HEALTH_PROBE.reset(token)


def in_status_health_probe() -> bool:
    """True while top-level ``status`` / ``service status`` acquires its client."""
    return _IN_STATUS_HEALTH_PROBE.get()


def _is_loopback_endpoint(endpoint: str) -> bool:
    """True when *endpoint* is empty or targets the local loopback interface."""
    if not endpoint:
        return True
    parsed = urllib.parse.urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _normalize_version(value: str) -> str:
    """Normalize PEP 440 prerelease separators while keeping local suffixes exact."""
    base, plus, local = value.strip().partition("+")
    normalized = re.sub(r"[-_](?=(?:dev|post)\d+$)", ".", base, flags=re.IGNORECASE)
    normalized = re.sub(r"[-_.](?=(?:rc|a|b)\d+$)", "", normalized, flags=re.IGNORECASE).lower()
    return f"{normalized}+{local}" if plus else normalized


def _compare_versions(daemon: str, expected: str) -> str:
    """Compare *daemon* against *expected* -> ``current``/``older``/``newer``/``different``."""
    left_norm = _normalize_version(daemon)
    right_norm = _normalize_version(expected)
    if left_norm == right_norm:
        return "current"
    try:
        from packaging.version import InvalidVersion, Version

        left = Version(left_norm)
        right = Version(right_norm)
    except (ImportError, InvalidVersion):
        return "different"
    if left == right:
        return "current"
    left_pub = Version(left.public)
    right_pub = Version(right.public)
    if left_pub < right_pub:
        return "older"
    if left_pub > right_pub:
        return "newer"
    return "different"


def _read_marker_name(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    if (
        not raw
        or len(raw) > 200
        or any(ord(ch) < 32 for ch in raw)
        or "/" in raw
        or "\\" in raw
        or raw in (".", "..")
        or Path(raw).name != raw
    ):
        return None
    return raw


def _resolve_physical_slot(root: Path, name: str) -> Path | None:
    """Resolve a logical version selector to its physical short or legacy slot."""
    versions_dir = root / "versions"
    try:
        from ._installation_slot_binding import find_short_runtime_slot

        short_slot = find_short_runtime_slot(versions_dir, name)
    except (OSError, ValueError):
        return None
    except ImportError:
        short_slot = None
    if short_slot is not None:
        return short_slot
    return versions_dir / name


def _slot_is_usable(root: Path, name: str) -> bool:
    target = _resolve_physical_slot(root, name)
    if target is None:
        return False
    marker = target / ".install-complete.json"
    rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    if not target.is_dir() or not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("version") != name:
        return False
    return (target / ".venv" / rel_py).is_file() or (target / rel_py).is_file()


def _selected_slot_version(install_root: Path | None) -> str | None:
    """Read the effective installed slot name without mutating state."""
    root = install_root
    if root is None:
        try:
            from .install_paths import INSTALL_DIR_ENV, install_dir

            root = install_dir()
            if not os.environ.get(INSTALL_DIR_ENV):
                # Only consult the default install root when executing from one
                # of its own versioned slots (avoids leaking host state into
                # source checkouts or isolated tests).
                import sys

                versions_root = (root / "versions").resolve()
                if not Path(sys.prefix).resolve().is_relative_to(versions_root):
                    return None
        except Exception:
            return None
    selected = _read_marker_name(root / "current-version")
    versions_dir = root / "versions"
    if versions_dir.is_dir() and (not selected or not _slot_is_usable(root, selected)):
        lkg = _read_marker_name(root / "last-known-good")
        if lkg and _slot_is_usable(root, lkg):
            return lkg
    return selected


def format_status_skew_warning(
    info: dict[str, Any],
    *,
    base: str = "",
    forwarded: bool = False,
    client_version: str | None = None,
    client_protocol: int | None = None,
    client_min_protocol: int | None = None,
    install_root: Path | None = None,
) -> str | None:
    """Return an actionable warning when the running daemon is skewed from the client."""
    if client_version is None:
        from . import __version__

        client_version = __version__
    if client_protocol is None or client_min_protocol is None:
        from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

        if client_protocol is None:
            client_protocol = HTTP_PROTOCOL_VERSION
        if client_min_protocol is None:
            client_min_protocol = HTTP_PROTOCOL_MIN_SUPPORTED

    raw_version = info.get("version")
    daemon_version = (
        raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
    )
    raw_proto = info.get("protocol_version")
    daemon_proto = raw_proto if type(raw_proto) is int and raw_proto > 0 else None
    raw_min = info.get("min_protocol_version")
    daemon_min = raw_min if type(raw_min) is int and raw_min >= 0 else 0

    is_local = (not forwarded) and _is_loopback_endpoint(base)
    client_protocol_too_old = (
        daemon_proto is not None and daemon_min > client_protocol
    )
    daemon_protocol_too_old = (
        daemon_proto is not None and daemon_proto < client_min_protocol
    )
    protocol_incompatible = client_protocol_too_old or daemon_protocol_too_old
    protocol_older = (
        daemon_version is not None
        and daemon_proto is not None
        and daemon_proto < client_protocol
    )
    version_rel = (
        _compare_versions(daemon_version, client_version)
        if daemon_version is not None and client_version
        else "current"
    )
    selected = (
        _selected_slot_version(install_root) if (is_local and daemon_version is not None) else None
    )
    selected_rel = (
        _compare_versions(daemon_version, selected)
        if daemon_version is not None and selected is not None
        else "current"
    )

    if (
        not protocol_incompatible
        and not protocol_older
        and version_rel == "current"
        and selected_rel == "current"
    ):
        return None

    show_proto = daemon_proto is not None and (protocol_incompatible or protocol_older)
    daemon_desc = daemon_version or "unknown"
    if show_proto:
        if client_protocol_too_old:
            daemon_desc = f"{daemon_desc} (protocol {daemon_min}-{daemon_proto})"
        else:
            daemon_desc = f"{daemon_desc} (protocol {daemon_proto})"

    if version_rel != "current" or protocol_older or protocol_incompatible:
        expected_desc = f"installed client is {client_version}"
        if show_proto:
            expected_desc = f"{expected_desc} (protocol {client_protocol})"
        if (
            selected is not None
            and selected_rel != "current"
            and _compare_versions(selected, client_version) != "current"
        ):
            expected_desc = f"{expected_desc}, selected slot is {selected}"
    else:
        expected_desc = f"selected runtime slot is {selected}"

    daemon_stale = (
        not client_protocol_too_old
        and (
            version_rel == "older"
            or protocol_older
            or daemon_protocol_too_old
            or selected_rel == "older"
        )
    )
    if client_protocol_too_old:
        impact = (
            "; this client predates the daemon's minimum supported protocol and "
            "requests will fail with HTTP 426"
        )
    elif daemon_stale:
        impact = "; commands requiring newer capabilities may fail with HTTP 426"
    else:
        impact = ""

    if client_protocol_too_old or (
        version_rel == "newer"
        and not protocol_older
        and not daemon_protocol_too_old
        and selected_rel == "current"
    ):
        remediation = "Update the agent-bridge client or verify the active installation."
    elif is_local:
        remediation = "Run 'agent-bridge service restart' to activate the current daemon version."
    else:
        remediation = (
            "Restart the host agent-bridge service to activate the current daemon version."
        )

    return (
        f"[WARN] Daemon version skew: running daemon is {daemon_desc}, "
        f"{expected_desc}{impact}. {remediation}"
    )


def print_status_health(
    info: dict[str, Any], *, base: str = "", forwarded: bool = False,
) -> None:
    """Print human-readable daemon health plus any version-skew warning."""
    svc = info.get("service", "agent-bridge")
    if base:
        print(f"[OK] agent-bridge is running -- {svc} ({base})")
    else:
        print(f"[OK] agent-bridge is running -- {svc}")
    warning = format_status_skew_warning(info, base=base, forwarded=forwarded)
    if warning:
        print(warning)


def unreattached_legacy_restart_sessions(
    sessions: dict[str, Any], reattached_ids: set[str],
) -> list[str]:
    """Return previously active/recoverable legacy sessions still stopped after restart."""
    from .session_status import SessionStatus

    pre_restart_recoverable = {
        SessionStatus.IDLE.value,
        SessionStatus.RUNNING.value,
        SessionStatus.STARTING.value,
        SessionStatus.STOPPED.value,
    }
    return sorted(
        sid
        for sid, session in sessions.items()
        if sid not in reattached_ids
        and getattr(session, "restart_status", None) in pre_restart_recoverable
        and getattr(session, "status", None) == SessionStatus.STOPPED
        and bool(getattr(session, "background_recovery_enabled", True))
    )


