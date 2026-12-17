"""Host credential-relay port discovery and on-demand ``agent-bridge`` ensure.

Resolves the active ``agent-bridge`` state directory across explicit overrides,
same-cell ``COPILOT_EXTENSIONS_CONTEXT`` installations, sibling application
footprints, and the legacy ``~/.agent-bridge`` root, and starts ``agent-bridge``
automatically before CodeSpace connect when the host credential relay is not
listening.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from . import worktrees
from ._peer_launch import ContextRefused, launch_prefix
from .config import _runtime_dir

log = logging.getLogger("agent-codespaces")

_LEGACY_BRIDGE_DIRNAME = ".agent-bridge"  # marketplace-isolation: allow registry
_ELEVATED_SUBDIR = "elevated"
_ENV_SCRUB = frozenset({
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "__PYVENV_LAUNCHER__",
})
_DEFAULT_ENSURE_TIMEOUT = 45.0
_DEFAULT_ENSURE_POLL = 2.0


def _normalize_bridge_root(path: Path) -> Path:
    expanded = path.expanduser()
    if expanded.name.casefold() == _ELEVATED_SUBDIR:
        return expanded.parent
    return expanded


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _explicit_bridge_override() -> Path | None:
    cfg_override = os.environ.get("AGENT_BRIDGE_CONFIG_DIR", "").strip()
    if cfg_override:
        return _normalize_bridge_root(Path(cfg_override))
    install_override = os.environ.get("AGENT_BRIDGE_INSTALL_DIR", "").strip()
    if install_override:
        return _normalize_bridge_root(Path(install_override))
    return None


def bridge_config_dirs() -> list[Path]:
    """Candidate primary ``agent-bridge`` config/state directories in priority order.

    An explicit ``AGENT_BRIDGE_CONFIG_DIR`` or ``AGENT_BRIDGE_INSTALL_DIR``
    override is honored exclusively so isolated callers and tests never read
    unrelated state roots. Under an explicit installation context without an
    override, discovery stays strictly bound to the same-cell Bridge root and
    never falls through to unrelated legacy or sibling footprints.
    """
    override = _explicit_bridge_override()
    if override is not None:
        return [override]

    if worktrees.explicit_context():
        try:
            own = worktrees.validate_context()
        except (ContextRefused, OSError, ValueError):
            return []
        if own is not None and isinstance(own.get("cellRoot"), str):
            return [Path(own["cellRoot"]) / "plugins" / "agent-bridge"]
        return []

    candidates: list[Path] = []
    runtime = _runtime_dir()
    if (
        runtime.name == "agent-codespaces"
        and runtime.parent.name == "apps"
        and runtime.parent.parent != runtime.parent
    ):
        candidates.append(runtime.parent / "agent-bridge")

    agent_home = os.environ.get("AGENT_HOME", "").strip()
    home = Path(agent_home).expanduser() if agent_home else Path.home()
    candidates.append(home / _LEGACY_BRIDGE_DIRNAME)
    return _dedupe_paths(candidates)


def _read_port_file(path: Path) -> int | None:
    try:
        txt = path.read_text(encoding="utf-8").strip()
        port = int(txt) if txt else 0
    except (OSError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def published_live_relay_port() -> int | None:
    """Read the live credential-relay port published by ``agent-bridge``.

    When multiple candidate footprints exist, prefers the first port that is
    currently listening on loopback, falling back to the first valid published
    port in priority order.
    """
    from .relay_launch import relay_listening

    dirs = bridge_config_dirs()
    parsed: list[int] = []
    for base in dirs:
        port = _read_port_file(base / "relay-port")
        if port is not None:
            parsed.append(port)
    if not parsed:
        return None
    if len(dirs) == 1 or len(parsed) == 1:
        return parsed[0]
    for port in parsed:
        if relay_listening(port):
            return port
    return parsed[0]


def resolve_relay_port_with_source(config: Any) -> tuple[int | None, str]:
    """Return ``(port, source)`` where source is ``published``, ``configured``, or ``none``."""
    published = published_live_relay_port()
    if published:
        return published, "published"
    try:
        configured = int(getattr(config.credentials, "relay_port", 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    if configured > 0:
        return configured, "configured"
    return None, "none"


def _powershell_bridge_shim() -> str | None:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if cleaned:
            candidate = Path(cleaned) / "agent-bridge.ps1"
            if candidate.is_file():
                return str(candidate)
    return None


def _bridge_cli_command() -> tuple[list[str], dict[str, str]] | None:
    """Resolve the selected ``agent-bridge`` CLI prefix and scrubbed environment."""
    env = {k: v for k, v in os.environ.items() if k not in _ENV_SCRUB}
    override = _explicit_bridge_override()
    if worktrees.explicit_context():
        try:
            own = worktrees.validate_context()
        except (ContextRefused, OSError, ValueError):
            return None
        if own is None or not isinstance(own.get("cellRoot"), str):
            return None
        peer_root = Path(own["cellRoot"]) / "plugins" / "agent-bridge"
        if override is not None and _path_key(override) != _path_key(peer_root):
            log.warning(
                "Refusing automatic agent-bridge ensure: explicit Bridge directory "
                "override (%s) conflicts with active installation context (%s)",
                override, peer_root,
            )
            return None
        if peer_root.exists() or peer_root.is_symlink():
            prefix = launch_prefix(
                "agent-codespaces",
                Path(own["pluginRoot"]),
                os.environ["COPILOT_EXTENSIONS_CONTEXT"],
                "agent-bridge",
            )
            return prefix, env
        return None

    binary = shutil.which("agent-bridge")
    if binary:
        if os.name == "nt" and Path(binary).suffix.lower() == ".ps1":
            host = (
                Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32"
                / "WindowsPowerShell"
                / "v1.0"
                / "powershell.exe"
            )
            return [
                str(host), "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", binary,
            ], env
        return [binary], env

    if os.name == "nt":
        ps1 = _powershell_bridge_shim()
        if ps1:
            host = (
                Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32"
                / "WindowsPowerShell"
                / "v1.0"
                / "powershell.exe"
            )
            return [
                str(host), "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", ps1,
            ], env
    return None


def _ensure_disabled() -> bool:
    return (
        os.environ.get("AGENT_BRIDGE_NO_ENSURE") == "1"
        or os.environ.get("AGENT_CODESPACES_NO_BRIDGE_ENSURE") == "1"
    )


def ensure_bridge_credential_relay(
    config: Any,
    *,
    timeout: float = _DEFAULT_ENSURE_TIMEOUT,
    poll_after: float = _DEFAULT_ENSURE_POLL,
    listening_fn: Callable[[int], bool] | None = None,
) -> tuple[int | None, bool]:
    """Ensure the host ``agent-bridge`` daemon and credential relay are listening.

    Returns ``(resolved_port, is_listening)``. Fast-paths without spawning any
    subprocess when a published or explicitly configured port is already
    listening. Otherwise invokes ``agent-bridge service start`` (which reaps
    dead advertised routes and boots the daemon + relay) and waits briefly for
    the live port to answer TCP.
    """
    from .relay_launch import relay_listening

    check_listening = listening_fn or relay_listening
    port, _source = resolve_relay_port_with_source(config)
    if port is not None and check_listening(port):
        return port, True
    if _ensure_disabled():
        return port, False

    resolved_cli = _bridge_cli_command()
    if resolved_cli is None:
        return port, False
    prefix, env = resolved_cli
    try:
        subprocess.run(
            [*prefix, "service", "start"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError, ContextRefused) as exc:
        log.debug("Automatic agent-bridge ensure failed: %s", exc)

    deadline = time.monotonic() + max(0.0, poll_after)
    while True:
        port, _source = resolve_relay_port_with_source(config)
        if port is not None and check_listening(port):
            return port, True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return port, False
        time.sleep(min(0.2, remaining))


def prepare_ssh_relay_port(
    config: Any,
    codespace_name: str,
    *,
    no_relay: bool,
    effective_port_fn: Callable[[Any], int],
    listening_fn: Callable[[int], bool],
    warn_fn: Callable[..., bool],
    telemetry_note: Callable[..., Any],
) -> int:
    """Resolve and auto-ensure the host credential relay before CodeSpace SSH."""
    from .relay_launch import LEGACY_RELAY_PORT

    relay_port = effective_port_fn(config)
    if no_relay:
        return relay_port

    resolved_port, _source = resolve_relay_port_with_source(config)
    if listening_fn(relay_port) and (
        resolved_port is not None or relay_port != LEGACY_RELAY_PORT
    ):
        return relay_port

    ensured_port, is_live = ensure_bridge_credential_relay(
        config, listening_fn=listening_fn,
    )
    resolved_port, _source = resolve_relay_port_with_source(config)
    relay_port = ensured_port if ensured_port is not None else effective_port_fn(config)
    if is_live or (resolved_port is not None and listening_fn(relay_port)):
        return relay_port

    telemetry_note("credential_relay", "failure", "relay_not_listening")
    if resolved_port is not None:
        log.warning(
            "Credential relay not listening on 127.0.0.1:%d before connecting "
            "to %s -- git auth over the relay will fail (#122)",
            resolved_port, codespace_name,
        )
        warn_fn(resolved_port, codespace_name, context="CodeSpace connect")
    else:
        log.warning(
            "Credential relay not running (no live relay port published by "
            "agent-bridge) before connecting to %s -- git auth over the relay "
            "will fail (#122)",
            codespace_name,
        )
        warn_fn(None, codespace_name, context="CodeSpace connect")
    return relay_port
