"""Shared install-root helpers for agent-bridge runtime state."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys

INSTALL_DIR_ENV = "AGENT_BRIDGE_INSTALL_DIR"
CONFIG_DIR_ENV = "AGENT_BRIDGE_CONFIG_DIR"
LEGACY_INSTALL_DIRNAME = ".agent-bridge"  # marketplace-isolation: allow legacy-compatibility
ELEVATED_SUBDIR = "elevated"
SCOPED_SERVICE_HASH_LENGTH = 12
LEGACY_DEFAULT_PORT = 9280


def default_port() -> int:
    """Legacy client-fallback port when no active routing table exists."""
    return LEGACY_DEFAULT_PORT


def normalized_path(path: Path) -> str:
    raw = os.path.abspath(os.fspath(path.expanduser()))
    if os.name == "nt":
        return os.path.normcase(raw).replace("/", "\\")
    return os.path.normpath(raw)


def legacy_install_dir() -> Path:
    """The historic machine-global agent-bridge install root."""
    return Path.home() / LEGACY_INSTALL_DIRNAME


def install_dir() -> Path:
    """The primary agent-bridge install root for this process."""
    override = os.environ.get(INSTALL_DIR_ENV) or os.environ.get("AGENT_BRIDGE_HOME")
    if override:
        return Path(override).expanduser()

    from agent_procutil._daemon_instance_identity import runtime_slot_paths
    from .source_build import is_source_build_version

    prefix = Path(sys.prefix).resolve()
    layout = runtime_slot_paths(prefix)
    if (
        layout is not None
        and Path(__file__).resolve().is_relative_to(prefix)
        and (
            is_source_build_version(layout[0])
            or (prefix.name == ".venv" and uses_application_install_dir(Path(layout[2])))
        )
    ):
        return Path(layout[2])

    config_override = os.environ.get(CONFIG_DIR_ENV)
    if config_override:
        candidate = Path(config_override).expanduser()
        if candidate.name.casefold() == ELEVATED_SUBDIR:
            return candidate.parent

    from agent_procutil.footprint import peer_root

    return peer_root("agent-bridge", respect_env=False, strict=True)


def effective_config_dir() -> Path:
    """The active config/state root for this process."""
    override = os.environ.get(CONFIG_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return install_dir()


def uses_legacy_install_dir(path: Path | None = None) -> bool:
    """Whether ``path`` resolves to the historic machine-global install root."""
    candidate = install_dir() if path is None else path
    return normalized_path(candidate) == normalized_path(legacy_install_dir())


def uses_application_install_dir(path: Path | None = None) -> bool:
    """Whether ``path`` resolves to a standalone application-footprint root."""
    candidate = (install_dir() if path is None else path).expanduser()
    return (
        candidate.is_absolute()
        and candidate.name == "agent-bridge"
        and candidate.parent.name == "apps"
        and candidate.parent.parent != candidate.parent
    )


def worktrees_registry_dir(path: Path | None = None) -> Path:
    """The Worktrees registry directory paired with this installation."""
    from agent_procutil.footprint import registry_root

    # Use the same working-directory anchor as Bridge state, without following links.
    candidate = (install_dir() if path is None else path).expanduser().absolute()
    if uses_application_install_dir(candidate):
        return candidate.parent.parent / "registry"
    return registry_root(respect_env=False, strict=True)


def installation_suffix(path: Path | None = None) -> str:
    """Stable short suffix for non-legacy install roots, empty for legacy."""
    candidate = install_dir() if path is None else path
    if uses_legacy_install_dir(candidate):
        return ""
    return hashlib.sha256(normalized_path(candidate).encode("utf-8")).hexdigest()[
        :SCOPED_SERVICE_HASH_LENGTH
    ]


def scheduled_task_name(path: Path | None = None) -> str:
    """Windows scheduled-task identity for the primary daemon."""
    suffix = installation_suffix(path)
    return "Agent Bridge" if not suffix else f"AgentBridge-{suffix}"


def systemd_unit_name(path: Path | None = None) -> str:
    """POSIX systemd user-unit identity for the primary daemon."""
    suffix = installation_suffix(path)
    _base = "agent-bridge.service"  # marketplace-isolation: allow cell-derived-suffix
    return _base if not suffix else f"agent-bridge-{suffix}.service"


def elevated_task_name(path: Path | None = None) -> str:
    """Windows scheduled-task identity for the elevated sub-daemon."""
    suffix = installation_suffix(path)
    return "agent-bridge-elevated" if not suffix else f"agent-bridge-elevated-{suffix}"
