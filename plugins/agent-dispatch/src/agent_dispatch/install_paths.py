"""Shared install-root helpers for agent-dispatch runtime state."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

INSTALL_DIR_ENV = "AGENT_DISPATCH_INSTALL_DIR"
LEGACY_INSTALL_DIRNAME = ".agent-dispatch"  # marketplace-isolation: allow legacy-compatibility
SCOPED_SERVICE_HASH_LENGTH = 12

# Python 3.14's native POSIX scanner preserves an unterminated brace tail.
_POSIX_ENV_REFERENCE = re.compile(
    r"\$(\w+|\{[^}]*\})"
    + (r"|(?P<unclosed>\$\{[^}]*$)" if sys.version_info >= (3, 14) else ""),
    re.ASCII,
)
_WINDOWS_ENV_REFERENCE = re.compile(
    r"'[^']*(?:'|$)|\$\$|%%|\$\{([^}]*)\}|\$([A-Za-z0-9_-]+)|%([^%]*)%"
    r"|(?P<unclosed>\$\{[^}]*$|%[^%]*$)"
)


def _expand_service_env_value(value: str, env: dict[str, str]) -> str:
    windows = os.name == "nt"
    pattern = _WINDOWS_ENV_REFERENCE if windows else _POSIX_ENV_REFERENCE

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if windows:
            if token.startswith("'") or match.group("unclosed") is not None:
                return token
            if token in ("$$", "%%"):
                return token[0]
            name = next(group for group in match.groups() if group is not None).upper()
        else:
            if match.lastgroup == "unclosed":
                return token
            name = match.group(1)
            if name.startswith("{"):
                name = name[1:-1]
        return env.get(name, token)

    return pattern.sub(replace, value)


def normalized_path(path: Path) -> str:
    raw = os.path.abspath(os.fspath(path.expanduser()))
    if os.name == "nt":
        return os.path.normcase(raw).replace("/", "\\")
    return os.path.normpath(raw)


def legacy_install_dir() -> Path:
    """The historic machine-global agent-dispatch install root."""
    return Path.home() / LEGACY_INSTALL_DIRNAME


def _running_application_install_dir() -> Path | None:
    """Return this process's ``<suite>/apps/agent-dispatch`` root when running from an app slot."""
    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    prefix = Path(sys.prefix).resolve()
    layout = runtime_slot_paths(prefix)
    if (
        prefix.name == ".venv"
        and layout is not None
        and uses_application_install_dir(Path(layout[2]))
        and Path(__file__).resolve().is_relative_to(prefix)
    ):
        return Path(layout[2])
    return None


def _selector_is_new(suite_root: Path) -> bool:
    selector = suite_root / "install-footprint"
    try:
        info = selector.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    try:
        return selector.read_text(encoding="ascii", errors="strict").strip() == "new"
    except (OSError, UnicodeDecodeError):
        return False


def install_dir() -> Path:
    """The active agent-dispatch install root for this process."""
    override = os.environ.get(INSTALL_DIR_ENV)
    if override:
        override_path = Path(override).expanduser()
        if (
            not os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
            and normalized_path(override_path) == normalized_path(legacy_install_dir())
        ):
            app_root = _running_application_install_dir()
            if app_root is not None and _selector_is_new(app_root.parent.parent):
                return app_root
        return override_path
    app_root = _running_application_install_dir()
    if app_root is not None:
        return app_root
    return legacy_install_dir()


def uses_legacy_install_dir(path: Path | None = None) -> bool:
    """Whether ``path`` resolves to the historic machine-global install root."""
    candidate = install_dir() if path is None else path
    return normalized_path(candidate) == normalized_path(legacy_install_dir())


def uses_application_install_dir(path: Path | None = None) -> bool:
    """Whether ``path`` resolves to a standalone application-footprint root."""
    candidate = (install_dir() if path is None else path).expanduser()
    return (
        candidate.is_absolute()
        and candidate.name == "agent-dispatch"
        and candidate.parent.name == "apps"
        and candidate.parent.parent != candidate.parent
    )


def sibling_install_dir(plugin_id: str, own_root: Path | None = None) -> Path:
    """Sibling runtime root beside this standalone Dispatch installation."""
    candidate = (install_dir() if own_root is None else own_root).expanduser()
    if uses_application_install_dir(candidate):
        return candidate.parent / plugin_id
    return Path.home() / f".{plugin_id}"  # marketplace-isolation: allow legacy-compatibility


def native_sibling_install_dir(
    plugin_id: str, own_root: Path | None = None,
) -> Path | None:
    """Sibling runtime root for context-free legacy or application-footprint Dispatch."""
    candidate = (install_dir() if own_root is None else own_root).expanduser()
    if uses_legacy_install_dir(candidate):
        return Path.home() / f".{plugin_id}"  # marketplace-isolation: allow legacy-compatibility
    if uses_application_install_dir(candidate):
        return candidate.parent / plugin_id
    return None


def worktrees_registry_dir(path: Path | None = None) -> Path:
    """The Worktrees registry directory paired with this installation."""
    candidate = (install_dir() if path is None else path).expanduser()
    if uses_application_install_dir(candidate):
        return candidate.parent.parent / "registry"
    return Path.home() / ".agent-worktrees"  # marketplace-isolation: allow registry


def installation_suffix(path: Path | None = None) -> str:
    """Stable short suffix for non-legacy install roots, empty for legacy."""
    candidate = install_dir() if path is None else path
    if uses_legacy_install_dir(candidate):
        return ""
    return hashlib.sha256(normalized_path(candidate).encode("utf-8")).hexdigest()[
        :SCOPED_SERVICE_HASH_LENGTH
    ]


def apply_service_env_overlay(
    env: dict[str, str], install_dir_path: Path, *, strict: bool = False,
) -> dict[str, str]:
    """Overlay ``service.env`` (token / host-port pins) onto ``env`` in place.

    Every detached coordinator spawn -- the first-use bootstrap in
    ``__main__.py`` AND a zero-downtime cutover's replacement in
    ``coordinator_cli.py`` -- must apply this identically, so the durable,
    installed config (most critically ``AGENT_DISPATCH_CONTROL_TOKEN`` /
    ``_COMMAND``) is guaranteed regardless of which process happened to
    trigger that particular spawn.

    A cutover can be triggered from any process context -- the
    systemd/Scheduled-Task supervisor (which loads ``service.env`` itself via
    its unit's ``EnvironmentFile``), a plain CLI invocation, or a self-update
    -- and only the supervisor's own happens to carry the durable settings
    ambiently. Without this overlay, a replacement coordinator spawned from
    any other context would come up missing the control-token command (and
    any other installed pin), and evaluator/producer-scope registrations
    would fail with ``control_authority_not_configured``.

    Variable references use this captured mapping, including earlier pins,
    rather than the triggering process's unrelated environment.
    Returns ``env`` for convenient chaining; mutates it in place.
    """
    env_file = install_dir_path / "service.env"
    if strict:
        try:
            env_file.lstat()
        except FileNotFoundError:
            return env
        from .registrar_discovery import _parse_env_file

        for key, value in _parse_env_file(env_file, strict=True).items():
            env[key.upper() if os.name == "nt" else key] = _expand_service_env_value(value, env)
        return env
    if env_file.is_file():
        try:
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                key = k.strip()
                if os.name == "nt":
                    key = key.upper()
                env[key] = _expand_service_env_value(v.strip(), env)
        except OSError:
            pass
    return env


def coordinator_service_environment(
    inherited: dict[str, str], root: Path, *, strict: bool = False,
) -> dict[str, str]:
    """Select the coordinator registrar independently of its initiating profile."""
    env = dict(inherited)
    key = "AGENT_DISPATCH_REGISTRAR_DIR"
    if os.name == "nt":
        env = {name: value for name, value in env.items() if name.upper() != key}
    env[key] = str(root.expanduser().absolute() / "registrar")
    return apply_service_env_overlay(env, root, strict=strict)


def _validate_captured_root_pins(
    original: dict[str, str], effective: dict[str, str], root: Path, *, source_name: str,
) -> dict[str, str]:
    from . import config

    if effective.get(INSTALL_DIR_ENV) != original.get(INSTALL_DIR_ENV) and (
        not effective.get(INSTALL_DIR_ENV) or Path(effective[INSTALL_DIR_ENV]).expanduser() != root
    ):
        raise ValueError(f"{source_name} cannot redirect the selected installation")
    key = "COPILOT_EXTENSIONS_CONTEXT"
    if effective.get(key, "").strip() != original.get(key, "").strip():
        raise ValueError(f"{source_name} cannot change installation context")
    routing = config.routing_dir()
    key = config.ROUTING_DIR_ENV
    if effective.get(key) != original.get(key) and Path(effective.get(key) or root).expanduser() != routing:
        raise ValueError(f"{source_name} cannot redirect the selected routing directory")
    effective[INSTALL_DIR_ENV] = str(root)
    effective[key] = str(routing)
    return effective


def capture_service_environment(root: Path) -> dict[str, str]:
    original = dict(os.environ)
    effective = coordinator_service_environment(original, root, strict=True)
    return _validate_captured_root_pins(original, effective, root, source_name="service.env")


def capture_supervisor_environment(
    root: Path, profile: Path | None = None, *, base: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build supervisor environment from ``supervisor.env`` (or a classic profile), never ``service.env``."""
    original = dict(os.environ if base is None else base)
    effective = dict(original)
    key = "AGENT_DISPATCH_REGISTRAR_DIR"
    if os.name == "nt":
        effective = {name: value for name, value in effective.items() if name.upper() != key}
    effective[key] = str(root.expanduser().absolute() / "registrar")
    env_file = root / "supervisor.env" if profile is None else profile
    try:
        env_file.lstat()
    except FileNotFoundError:
        pass
    else:
        from .registrar_discovery import _parse_env_file

        for k, value in _parse_env_file(env_file, strict=True).items():
            effective[k.upper() if os.name == "nt" else k] = _expand_service_env_value(value, effective)
    return _validate_captured_root_pins(original, effective, root, source_name=env_file.name)


def coordinator_config_identity(
    root: Path,
    *,
    load_config_fn: Callable[[], Any],
    config_identity_fn: Callable[..., str],
) -> str:
    """Compute coordinator config identity using ``service.env`` without leaking it into the caller."""
    previous = dict(os.environ)
    captured = capture_service_environment(root)
    try:
        os.environ.clear()
        os.environ.update(captured)
        return str(config_identity_fn(load_config_fn(), base_dir=root))
    finally:
        os.environ.clear()
        os.environ.update(previous)
