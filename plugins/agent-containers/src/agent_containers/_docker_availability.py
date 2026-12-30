"""Helpers distinguishing an absent Docker daemon from configured Docker failures."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import ContainersConfig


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


def is_docker_daemon_absent(exc: RuntimeError) -> bool:
    """True only when a local Docker engine pipe/socket is absent, not on remote/auth/runtime errors."""
    text = str(exc).lower().replace("\\", "/")
    if any(token in text for token in ("permission denied", "access denied", "access is denied")):
        return False
    if any(scheme in text for scheme in ("tcp://", "http://", "https://", "ssh://")):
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
