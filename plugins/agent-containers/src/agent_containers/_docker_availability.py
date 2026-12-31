"""Helpers distinguishing an absent Docker daemon from configured Docker failures."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import ContainersConfig

_URL_SCHEME_RE = re.compile(r"(tcp|https?|ssh)://([^/\s\"']+)")


def has_explicit_docker_fleets(config: ContainersConfig) -> bool:
    """True when at least one fleet explicitly configures Docker provisioning."""
    return any(
        not getattr(f, "driver", None)
        and any(
            getattr(f, key, None)
            for key in ("repo", "image", "devcontainer_path", "devcontainer_config")
        )
        for f in (getattr(config, "fleets", None) or {}).values()
    )


def _has_remote_docker_url(text: str) -> bool:
    for scheme, authority in _URL_SCHEME_RE.findall(text):
        # Docker's Go HTTP client encodes local named pipes and Unix sockets as
        # http://%2f%2f.%2fpipe%2fdocker_engine/... or http://%2fvar%2frun%2fdocker.sock/...
        if scheme == "http" and authority.startswith("%2f"):
            continue
        return True
    return False


def is_docker_daemon_absent(exc: RuntimeError) -> bool:
    """True only when a local Docker engine pipe/socket is absent, not on remote/auth/runtime errors."""
    text = str(exc).lower().replace("\\", "/")
    if any(token in text for token in ("permission denied", "access denied", "access is denied")):
        return False
    if _has_remote_docker_url(text):
        return False
    if (
        ("open //./pipe/docker_engine:" in text or "open //./pipe/dockerdesktoplinuxengine:" in text)
        and "the system cannot find the file specified" in text
    ):
        return True
    if "cannot connect to the docker daemon at unix://" in text:
        return True
    return "dial unix " in text and "no such file or directory" in text


def allow_docker_unavailable(
    config: ContainersConfig,
    has_driver_fleets: bool,
    has_docker_fleets: bool,
    exc: RuntimeError,
) -> bool:
    """True when Docker unavailability may be treated as empty Docker inventory."""
    return (has_driver_fleets and not has_docker_fleets) or (
        is_docker_daemon_absent(exc) and not has_explicit_docker_fleets(config)
    )


def _persisted_docker_context_is_default() -> bool:
    """True only when Docker CLI config selects the default context (or is absent)."""
    config_dir = Path(os.environ["DOCKER_CONFIG"]) if os.environ.get("DOCKER_CONFIG") else (Path.home() / ".docker")
    config_file = config_dir / "config.json"
    try:
        text = config_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except (OSError, UnicodeError):
        return False
    try:
        raw = json.loads(text)
    except ValueError:
        return False
    if not isinstance(raw, dict):
        return False
    current = raw.get("currentContext")
    if current is None or current == "":
        return True
    return isinstance(current, str) and current == "default"


def local_docker_daemon_unavailable() -> bool:
    """Fast probe returning True only when the effective context uses an absent default endpoint.

    Returns False whenever ``DOCKER_HOST`` or ``DOCKER_CONTEXT`` is set, a
    persisted Docker ``currentContext`` selects a non-default or unreadable
    context (honoring ``DOCKER_CONFIG``), or the default local pipe/socket
    exists, so collision checks still query Docker whenever it could be active.
    """
    if (
        os.environ.get("DOCKER_HOST")
        or os.environ.get("DOCKER_CONTEXT")
        or os.environ.get("DOCKER_TLS_VERIFY")
        or os.environ.get("DOCKER_CERT_PATH")
    ):
        return False
    if not _persisted_docker_context_is_default():
        return False
    try:
        if sys.platform == "win32":
            return not (
                os.path.exists(r"\\.\pipe\docker_engine")
                or os.path.exists(r"\\.\pipe\dockerDesktopLinuxEngine")
            )
        return not Path("/var/run/docker.sock").exists()
    except OSError:
        return False
