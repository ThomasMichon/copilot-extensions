"""Shared install-root helpers for agent-dispatch runtime state."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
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


_COORDINATOR_SHARED_KEYS = ("AGENT_DISPATCH_TOKEN", "AGENT_DISPATCH_DB")
COORDINATOR_CONFIG_IDENTITY_ENV = "_AGENT_DISPATCH_COORDINATOR_CONFIG_IDENTITY"
SUPERVISOR_PROFILE_KEYS_ENV = "_AGENT_DISPATCH_SUPERVISOR_PROFILE_KEYS"


def _del_env_key(env: dict[str, str], key: str) -> None:
    if os.name == "nt":
        upper = key.upper()
        for existing in [name for name in env if name.upper() == upper]:
            del env[existing]
    else:
        env.pop(key, None)


def _set_env_key(env: dict[str, str], key: str, value: str) -> None:
    _del_env_key(env, key)
    env[key.upper() if os.name == "nt" else key] = value


def _get_env_key(env: Mapping[str, str], key: str) -> str | None:
    if os.name == "nt":
        upper = key.upper()
        for existing, value in env.items():
            if existing.upper() == upper:
                return value
        return None
    return env.get(key)


def clean_supervisor_base(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Strip carried coordinator-identity and previously applied profile keys."""
    cleaned = dict(os.environ if env is None else env)
    prior_keys = _get_env_key(cleaned, SUPERVISOR_PROFILE_KEYS_ENV) or ""
    for raw_key in prior_keys.split(","):
        key = raw_key.strip()
        if key:
            _del_env_key(cleaned, key)
    _del_env_key(cleaned, SUPERVISOR_PROFILE_KEYS_ENV)
    _del_env_key(cleaned, COORDINATOR_CONFIG_IDENTITY_ENV)
    return cleaned


@contextmanager
def temporary_environment(env: dict[str, str] | None) -> Iterator[None]:
    if env is None:
        yield
        return
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(env)
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def capture_supervisor_environment(
    root: Path,
    *,
    profile_values: dict[str, str] | None = None,
    profile_name: str = "supervisor.env",
    base: Mapping[str, str] | None = None,
    service_env: dict[str, str] | None = None,
    coordinator_identity: str | None = None,
) -> dict[str, str]:
    """Build supervisor env from clean base + shared client pins + captured profile values."""
    original = dict(os.environ if base is None else base)
    effective = dict(original)
    _del_env_key(effective, COORDINATOR_CONFIG_IDENTITY_ENV)
    _del_env_key(effective, SUPERVISOR_PROFILE_KEYS_ENV)
    if service_env is not None:
        for shared_key in _COORDINATOR_SHARED_KEYS:
            value = _get_env_key(service_env, shared_key)
            if value is not None:
                _set_env_key(effective, shared_key, value)
    _set_env_key(effective, "AGENT_DISPATCH_REGISTRAR_DIR", str(root.expanduser().absolute() / "registrar"))
    if profile_values is not None:
        for k, value in profile_values.items():
            _set_env_key(effective, k, _expand_service_env_value(value, effective))
        if profile_values:
            _set_env_key(effective, SUPERVISOR_PROFILE_KEYS_ENV, ",".join(sorted(profile_values)))
    if coordinator_identity:
        _set_env_key(effective, COORDINATOR_CONFIG_IDENTITY_ENV, coordinator_identity)
    return _validate_captured_root_pins(original, effective, root, source_name=profile_name)


def coordinator_config_identity(
    root: Path,
    *,
    load_config_fn: Callable[[], Any],
    config_identity_fn: Callable[..., str],
    base: Mapping[str, str] | None = None,
    captured: dict[str, str] | None = None,
) -> str:
    """Return the pre-profile coordinator config identity without supervisor leakage."""
    if captured is not None:
        with temporary_environment(captured):
            return str(config_identity_fn(load_config_fn(), base_dir=root))
    if base is None:
        carried = _get_env_key(os.environ, COORDINATOR_CONFIG_IDENTITY_ENV)
        if carried:
            return carried
    source = clean_supervisor_base(os.environ) if base is None else dict(base)
    service_env = coordinator_service_environment(source, root, strict=True)
    service_env = _validate_captured_root_pins(source, service_env, root, source_name="service.env")
    with temporary_environment(service_env):
        return str(config_identity_fn(load_config_fn(), base_dir=root))


def successor_supervisor_environment(
    root: Path,
    *,
    load_config_fn: Callable[[], Any],
    config_identity_fn: Callable[..., str],
    profile_values: dict[str, str] | None = None,
    profile_name: str = "supervisor.env",
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Refresh coordinator pins, config identity, and profile values for a successor."""
    clean_base = clean_supervisor_base(base)
    service_env = coordinator_service_environment(clean_base, root, strict=True)
    service_env = _validate_captured_root_pins(
        clean_base, service_env, root, source_name="service.env",
    )
    coord_id = coordinator_config_identity(
        root,
        load_config_fn=load_config_fn,
        config_identity_fn=config_identity_fn,
        captured=service_env,
    )
    return capture_supervisor_environment(
        root,
        profile_values=profile_values,
        profile_name=profile_name,
        base=clean_base,
        service_env=service_env,
        coordinator_identity=coord_id,
    )


def resolve_plan_supervisor_environment(
    root: Path,
    plan: Any,
    *,
    base: dict[str, str],
    service_env: dict[str, str],
    coordinator_identity: str,
    default_env: dict[str, str],
) -> dict[str, str]:
    """Validate and build the captured supervisor environment for a startup plan."""
    if hasattr(plan, "profile_values"):
        return capture_supervisor_environment(
            root, profile_values=plan.profile_values, base=base,
            service_env=service_env, coordinator_identity=coordinator_identity,
        )
    if hasattr(plan, "profile_environments"):
        for profile, _, _ in plan.profiles:
            capture_supervisor_environment(
                root, profile_values=plan.profile_environments.get(profile),
                profile_name=profile.name, base=base,
                service_env=service_env, coordinator_identity=coordinator_identity,
            )
    return default_env
