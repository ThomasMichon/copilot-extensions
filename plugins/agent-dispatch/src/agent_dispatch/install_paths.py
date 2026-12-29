"""Shared install-root helpers for agent-dispatch runtime state."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shlex
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .windows_wsl_adapter import WslAdapterPoller

INSTALL_DIR_ENV = "AGENT_DISPATCH_INSTALL_DIR"
CONTROL_TOKEN_COMMAND_ENV = "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"
CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV = "_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT"
_CONTROL_CREDENTIAL_ENV_KEYS = frozenset({
    "AGENT_DISPATCH_CONTROL_TOKEN",
    "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
})
_MAX_SERVICE_ENV_BYTES = 64 * 1024
_MAX_EXPANDED_VALUE_LEN = 8 * 1024
_MAX_TOTAL_EXPANDED_BYTES = 64 * 1024
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_WINDOWS_PERCENT_ENV_REFERENCE = re.compile(r"%([^%]+)%")
_SYSTEMD_DQ_ESCAPES = {'"': '"', "\\": "\\", "'": "'", "$": "$", "`": "`"}
_DISALLOWED_COMMAND_EXPANSION_KEYS = frozenset({
    "AGENT_DISPATCH_TOKEN",
    "AGENT_DISPATCH_TOKEN_COMMAND",
    "AGENT_DISPATCH_CONTROL_TOKEN",
    "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_TOKEN",
    "AGENT_DISPATCH_SHARED_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_PRODUCER_CAPABILITY",
    "AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND",
})
_DISALLOWED_CREDENTIAL_REF_RE = re.compile(
    r"(?:\$\{?|%)(?:"
    + "|".join(sorted(_DISALLOWED_COMMAND_EXPANSION_KEYS, key=len, reverse=True))
    + r")(?:[}%]|(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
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
    data_home = os.environ.get("AGENT_DISPATCH_HOME")
    if data_home:
        return Path(data_home).expanduser()
    app_root = _running_application_install_dir()
    if app_root is not None:
        return app_root
    from agent_procutil.footprint import peer_root

    return peer_root("agent-dispatch", respect_env=False, strict=True)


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
    from agent_procutil.footprint import registry_root

    return registry_root(respect_env=False, strict=True)


def installation_suffix(path: Path | None = None) -> str:
    """Stable short suffix for non-legacy install roots, empty for legacy."""
    candidate = install_dir() if path is None else path
    if uses_legacy_install_dir(candidate):
        return ""
    return hashlib.sha256(normalized_path(candidate).encode("utf-8")).hexdigest()[
        :SCOPED_SERVICE_HASH_LENGTH
    ]


def _apply_service_env_entry(
    env: dict[str, str], key: str, raw_value: str, *, strict: bool,
) -> None:
    windows = os.name == "nt"
    norm_key = key.upper() if windows else key
    if norm_key == CONTROL_TOKEN_COMMAND_ENV:
        if windows:
            expanded = _expand_windows_percent_bounded(
                raw_value, env, max_len=_MAX_EXPANDED_VALUE_LEN,
            )
            if expanded is None:
                if strict:
                    raise ValueError("control-token command exceeds expansion bounds in service.env")
                return
            env[norm_key] = expanded
        else:
            parsed = _parse_systemd_env_value(raw_value)
            if parsed is None:
                if strict:
                    raise ValueError("unsupported control-token command quoting in service.env")
                return
            env[norm_key] = parsed
        return
    env[norm_key] = _expand_service_env_value(raw_value, env)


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
    encoding = "utf-8-sig" if os.name == "nt" else "utf-8"
    if strict:
        try:
            env_file.lstat()
        except FileNotFoundError:
            return env
        from .registrar_discovery import _parse_env_file

        raw_bytes = env_file.read_bytes() if (os.name == "nt" and env_file.is_file()) else None
        if raw_bytes is not None and raw_bytes.startswith(b"\xef\xbb\xbf"):
            raw_bytes = raw_bytes[3:]
        for key, value in _parse_env_file(env_file, strict=True, content=raw_bytes).items():
            _apply_service_env_entry(env, key, value, strict=True)
        return env
    if env_file.is_file():
        try:
            for line in env_file.read_text(encoding=encoding, errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                _apply_service_env_entry(env, k.strip(), v.strip(), strict=False)
        except OSError:
            pass
    return env


def coordinator_service_environment(
    inherited: dict[str, str], root: Path, *, strict: bool = False,
) -> dict[str, str]:
    """Select the coordinator registrar independently of its initiating profile."""
    env = dict(inherited)
    if _get_env_key(env, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV):
        _del_env_key(env, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV)
        _del_env_key(env, CONTROL_TOKEN_COMMAND_ENV)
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
_SECRET_OVERLAY_KEYS = frozenset({"AGENT_DISPATCH_TOKEN"})
COORDINATOR_CONFIG_IDENTITY_ENV = "_AGENT_DISPATCH_COORDINATOR_CONFIG_IDENTITY"
SUPERVISOR_PRE_OVERLAY_ENV = "_AGENT_DISPATCH_SUPERVISOR_PRE_OVERLAY"
SUPERVISOR_PROFILE_SOURCE_ENV = "_AGENT_DISPATCH_SUPERVISOR_PROFILE_SOURCE"
SUPERVISOR_ISOLATED_ENV = "_AGENT_DISPATCH_SUPERVISOR_ISOLATED"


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
    """Restore pre-overlay env values and strip carried coordinator-identity metadata."""
    cleaned = dict(os.environ if env is None else env)
    raw_snapshot = _get_env_key(cleaned, SUPERVISOR_PRE_OVERLAY_ENV)
    if raw_snapshot:
        try:
            snapshot = json.loads(raw_snapshot)
        except json.JSONDecodeError:
            snapshot = None
        if isinstance(snapshot, dict):
            for key, prior in snapshot.items():
                if not isinstance(key, str) or not key.strip():
                    continue
                if prior is None:
                    _del_env_key(cleaned, key)
                elif isinstance(prior, str):
                    _set_env_key(cleaned, key, prior)
    _del_env_key(cleaned, SUPERVISOR_PRE_OVERLAY_ENV)
    _del_env_key(cleaned, SUPERVISOR_PROFILE_SOURCE_ENV)
    _del_env_key(cleaned, COORDINATOR_CONFIG_IDENTITY_ENV)
    _del_env_key(cleaned, SUPERVISOR_ISOLATED_ENV)
    return cleaned


def scrub_leaked_coordinator_env(
    env: dict[str, str],
    root: Path,
    *,
    profile_values: Mapping[str, str] | None = None,
) -> list[str]:
    """Strip coordinator-only service.env keys inherited from a pre-isolation incumbent."""
    if _get_env_key(env, SUPERVISOR_ISOLATED_ENV) == "1":
        return []
    removed: list[str] = []
    env_file = root / "service.env"
    if env_file.is_file():
        from .registrar_discovery import _parse_env_file

        raw_service = _parse_env_file(env_file, strict=True)
        expanded = coordinator_service_environment(dict(env), root, strict=True)
        preserved = {
            *(k.upper() for k in _COORDINATOR_SHARED_KEYS),
            *(k.upper() for k in (profile_values or ())),
            INSTALL_DIR_ENV.upper(),
            "AGENT_DISPATCH_REGISTRAR_DIR",
            "COPILOT_EXTENSIONS_CONTEXT",
            "AGENT_DISPATCH_ROUTING_DIR",
        }
        for key in raw_service:
            if key.upper() in preserved:
                continue
            current = _get_env_key(env, key)
            leaked = _get_env_key(expanded, key)
            if current is not None and current == leaked:
                _del_env_key(env, key)
                removed.append(key)
    _set_env_key(env, SUPERVISOR_ISOLATED_ENV, "1")
    return removed


def scrub_legacy_bootstrap_environment(
    daemon: Any, root: Path, *, logger: Any = None,
) -> list[str]:
    """Drop coordinator-only service.env vars leaked by a pre-isolation incumbent."""
    from .registrar_discovery import _parse_env_file

    if _get_env_key(os.environ, SUPERVISOR_ISOLATED_ENV) == "1":
        return []
    master_profile = getattr(daemon, "_master_profile", None)
    profile_values: Mapping[str, str] | None = None
    try:
        if master_profile is not None:
            if getattr(master_profile, "profile_values", None) is not None:
                profile_values = master_profile.profile_values
            elif master_profile.path.is_file():
                profile_values = _parse_env_file(master_profile.path, strict=True)
        elif (root / "supervisor.env").is_file():
            profile_values = _parse_env_file(root / "supervisor.env", strict=True)
        env_copy = dict(os.environ)
        removed = scrub_leaked_coordinator_env(env_copy, root, profile_values=profile_values)
        for key in removed:
            for existing in [name for name in list(os.environ) if name.upper() == key.upper()]:
                os.environ.pop(existing, None)
        os.environ[SUPERVISOR_ISOLATED_ENV] = "1"
        if hasattr(daemon, "pool_publication_enabled"):
            daemon.pool_publication_enabled = (
                (_get_env_key(os.environ, "AGENT_DISPATCH_POOL_PUBLICATION") or "").strip().lower()
                in {"1", "true", "yes", "on"}
            )
        if removed and logger is not None:
            logger.info(
                "Scrubbed legacy leaked coordinator service.env key(s) at supervisor bootstrap: %s",
                ", ".join(sorted(removed)),
            )
        return removed
    except (OSError, ValueError, RuntimeError):
        if logger is not None:
            logger.warning("Could not scrub legacy leaked coordinator env at supervisor bootstrap", exc_info=True)
        return []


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


def _record_pre_overlay(
    pre_overlay: dict[str, str | None], original: Mapping[str, str], key: str,
) -> None:
    norm = key.upper() if os.name == "nt" else key
    if norm in pre_overlay:
        return
    prior = _get_env_key(original, key)
    if prior is not None and norm.upper() in _SECRET_OVERLAY_KEYS:
        return
    pre_overlay[norm] = prior


def capture_supervisor_environment(
    root: Path,
    *,
    profile_values: dict[str, str] | None = None,
    profile_name: str = "supervisor.env",
    base: Mapping[str, str] | None = None,
    service_env: dict[str, str] | None = None,
    coordinator_identity: str | None = None,
    expand_profile_values: bool = True,
) -> dict[str, str]:
    """Build supervisor env from clean base + shared client pins + captured profile values."""
    original = dict(os.environ if base is None else base)
    effective = dict(original)
    _del_env_key(effective, COORDINATOR_CONFIG_IDENTITY_ENV)
    _del_env_key(effective, SUPERVISOR_PRE_OVERLAY_ENV)
    _del_env_key(effective, SUPERVISOR_PROFILE_SOURCE_ENV)
    pre_overlay: dict[str, str | None] = {}
    if service_env is not None:
        for shared_key in _COORDINATOR_SHARED_KEYS:
            value = _get_env_key(service_env, shared_key)
            if value is not None:
                _record_pre_overlay(pre_overlay, original, shared_key)
                _set_env_key(effective, shared_key, value)
    _set_env_key(effective, "AGENT_DISPATCH_REGISTRAR_DIR", str(root.expanduser().absolute() / "registrar"))
    if profile_values is not None:
        for k, value in profile_values.items():
            _record_pre_overlay(pre_overlay, original, k)
            _set_env_key(
                effective, k, _expand_service_env_value(value, effective)
                if expand_profile_values else value,
            )
        _set_env_key(effective, SUPERVISOR_PROFILE_SOURCE_ENV, profile_name)
    if pre_overlay:
        _set_env_key(effective, SUPERVISOR_PRE_OVERLAY_ENV, json.dumps(pre_overlay, sort_keys=True))
    _set_env_key(effective, SUPERVISOR_ISOLATED_ENV, "1")
    if coordinator_identity:
        _set_env_key(effective, COORDINATOR_CONFIG_IDENTITY_ENV, coordinator_identity)
    return _validate_captured_root_pins(original, effective, root, source_name=profile_name)


def coordinator_host_pin(env: Mapping[str, str]) -> str | None:
    return _get_env_key(env, "AGENT_DISPATCH_HOST")


def _config_from_env(env: Mapping[str, str], root: Path, bind_host: str | None) -> Any:
    from .config import Config, DEFAULT_HOST
    from .netinfo import resolve_coordinator_bind_host

    def _truthy(name: str) -> bool:
        return (_get_env_key(env, name) or "").strip().lower() in {"1", "true", "yes", "on"}

    raw_install = (_get_env_key(env, INSTALL_DIR_ENV) or "").strip()
    install_root = Path(raw_install).expanduser() if raw_install else root
    return Config(
        host=(
            resolve_coordinator_bind_host(DEFAULT_HOST, coordinator_host_pin(env), env=env, retry=False)
            if bind_host is None else bind_host
        ),
        db_path=_get_env_key(env, "AGENT_DISPATCH_DB") or str(install_root / "tasks.db"),
        pool_publication_enabled=_truthy("AGENT_DISPATCH_POOL_PUBLICATION"),
        relationship_admission=_get_env_key(env, "AGENT_DISPATCH_RELATIONSHIP_ADMISSION"),
        relationship_authority=_get_env_key(env, "AGENT_DISPATCH_RELATIONSHIP_AUTHORITY"),
    )


def _identity_for_env(
    root: Path,
    service_env: dict[str, str],
    *,
    load_config_fn: Callable[[], Any],
    config_identity_fn: Callable[..., str],
    bind_host: str | None,
) -> str:
    from . import config as config_mod

    if load_config_fn is config_mod.load_config:
        return str(config_identity_fn(_config_from_env(service_env, root, bind_host), base_dir=root))
    with temporary_environment(service_env):
        return str(config_identity_fn(load_config_fn(), base_dir=root))


def coordinator_config_identity(
    root: Path,
    *,
    load_config_fn: Callable[[], Any],
    config_identity_fn: Callable[..., str],
    base: Mapping[str, str] | None = None,
    captured: dict[str, str] | None = None,
    bind_host: str | None = None,
) -> str:
    """Return the pre-profile coordinator config identity without supervisor leakage."""
    if captured is not None:
        return _identity_for_env(
            root, captured, load_config_fn=load_config_fn, config_identity_fn=config_identity_fn,
            bind_host=bind_host,
        )
    if base is None:
        carried = _get_env_key(os.environ, COORDINATOR_CONFIG_IDENTITY_ENV)
        if carried:
            return carried
    source = clean_supervisor_base(os.environ) if base is None else dict(base)
    service_env = coordinator_service_environment(source, root, strict=True)
    service_env = _validate_captured_root_pins(source, service_env, root, source_name="service.env")
    return _identity_for_env(
        root, service_env, load_config_fn=load_config_fn, config_identity_fn=config_identity_fn,
        bind_host=bind_host,
    )


def successor_supervisor_environment(
    root: Path,
    *,
    load_config_fn: Callable[[], Any],
    config_identity_fn: Callable[..., str],
    profile_values: dict[str, str] | None = None,
    profile_name: str = "supervisor.env",
    base: Mapping[str, str] | None = None,
    bind_poller: WslAdapterPoller | None = None,
) -> dict[str, str]:
    """Refresh coordinator pins, config identity, and profile values for a successor."""
    source_env = os.environ if base is None else base
    already_isolated = _get_env_key(source_env, SUPERVISOR_ISOLATED_ENV) == "1"
    clean_base = clean_supervisor_base(source_env)
    if not already_isolated:
        scrub_leaked_coordinator_env(clean_base, root, profile_values=profile_values)
        _del_env_key(clean_base, SUPERVISOR_ISOLATED_ENV)
    service_env = coordinator_service_environment(clean_base, root, strict=True)
    service_env = _validate_captured_root_pins(
        clean_base, service_env, root, source_name="service.env",
    )
    bind_host = None
    if bind_poller is not None:
        from .config import DEFAULT_HOST
        from .netinfo import resolve_coordinator_bind_host

        bind_host = resolve_coordinator_bind_host(
            DEFAULT_HOST, coordinator_host_pin(service_env), env=service_env, retry=False, poller=bind_poller,
        )
    coord_id = coordinator_config_identity(
        root,
        load_config_fn=load_config_fn,
        config_identity_fn=config_identity_fn,
        captured=service_env,
        bind_host=bind_host,
    )
    return capture_supervisor_environment(
        root,
        profile_values=profile_values,
        profile_name=profile_name,
        base=clean_base,
        service_env=service_env,
        coordinator_identity=coord_id,
    )


def strip_control_credential_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` with Dispatch control-bearer variables removed."""
    if os.name == "nt":
        return {k: v for k, v in env.items() if k.upper() not in _CONTROL_CREDENTIAL_ENV_KEYS}
    return {k: v for k, v in env.items() if k not in _CONTROL_CREDENTIAL_ENV_KEYS}


def _parse_service_env_assignments(
    raw_bytes: bytes, *, windows: bool,
) -> list[tuple[str, str]] | None:
    encoding = "utf-8-sig" if windows else "utf-8"
    try:
        text = raw_bytes.decode(encoding, errors="strict")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if not windows and any(line.rstrip().endswith("\\") for line in lines):
        return None
    assignments: list[tuple[str, str]] = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "=" not in s:
            return None
        key, value = s.split("=", 1)
        clean_key = key.strip()
        if _ENV_KEY_RE.fullmatch(clean_key) is None:
            return None
        assignments.append((clean_key.upper() if windows else clean_key, value.strip()))
    return assignments


def _parse_systemd_env_value(raw_value: str) -> str | None:
    """Parse one systemd ``EnvironmentFile=`` value (no variable expansion; strict unquoting)."""
    if not raw_value:
        return ""
    if raw_value[0] == "'":
        if len(raw_value) < 2 or raw_value[-1] != "'" or "'" in raw_value[1:-1]:
            return None
        return raw_value[1:-1]
    if raw_value[0] == '"':
        out: list[str] = []
        idx = 1
        end = len(raw_value)
        while idx < end:
            ch = raw_value[idx]
            if ch == "\\":
                if idx + 1 >= end:
                    return None
                mapped = _SYSTEMD_DQ_ESCAPES.get(raw_value[idx + 1])
                if mapped is None:
                    return None
                out.append(mapped)
                idx += 2
            elif ch == '"':
                return "".join(out) if idx == end - 1 else None
            else:
                out.append(ch)
                idx += 1
        return None
    if "\\" in raw_value:
        return None
    return raw_value


def _expand_windows_percent_bounded(
    value: str, env: Mapping[str, str], *, max_len: int,
) -> str | None:
    """Expand ``%VAR%`` references identically to .NET ``ExpandEnvironmentVariables``."""
    parts: list[str] = []
    pos = 0
    total_len = 0
    for match in _WINDOWS_PERCENT_ENV_REFERENCE.finditer(value):
        start, end = match.span()
        if start > pos:
            chunk = value[pos:start]
            total_len += len(chunk)
            if total_len > max_len:
                return None
            parts.append(chunk)
        token = match.group(0)
        replacement = env.get(match.group(1).upper(), token)
        total_len += len(replacement)
        if total_len > max_len:
            return None
        parts.append(replacement)
        pos = end
    if pos < len(value):
        tail = value[pos:]
        total_len += len(tail)
        if total_len > max_len:
            return None
        parts.append(tail)
    return "".join(parts)


def _utf8_byte_length(text: str) -> int | None:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def _stat_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)


def _ordinary_regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _windows_handle_owner_trusted(fd: int) -> bool:
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes
    import msvcrt
    from agent_procutil import _daemon_instance_owner

    try:
        handle = msvcrt.get_osfhandle(fd)
        advapi, kernel = _daemon_instance_owner._apis()
        advapi.GetSecurityInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi.GetSecurityInfo.restype = wintypes.DWORD
        owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
        error = advapi.GetSecurityInfo(
            wintypes.HANDLE(handle),
            1,
            1,
            ctypes.byref(owner),
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if error:
            return False
        try:
            owner_sid = _daemon_instance_owner._sid_text(owner)
        finally:
            kernel.LocalFree(descriptor)
        return bool(owner_sid) and owner_sid in _daemon_instance_owner._current_sids(os.getpid())
    except (OSError, ValueError):
        return False


def _read_trusted_service_env_bytes(env_file: Path) -> bytes | None:
    try:
        before = env_file.lstat()
    except OSError:
        return None
    if not _ordinary_regular_file(before) or before.st_size > _MAX_SERVICE_ENV_BYTES:
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    getuid = getattr(os, "getuid", None)
    try:
        fd = os.open(env_file, flags)
    except OSError:
        return None
    try:
        stream = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    try:
        with stream:
            actual = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(actual.st_mode)
                or actual.st_size > _MAX_SERVICE_ENV_BYTES
                or _stat_stamp(before) != _stat_stamp(actual)
                or (getuid is not None and actual.st_uid != getuid())
                or not _windows_handle_owner_trusted(stream.fileno())
            ):
                return None
            raw = stream.read(_MAX_SERVICE_ENV_BYTES + 1)
            after = os.fstat(stream.fileno())
    except OSError:
        return None
    if (
        len(raw) > _MAX_SERVICE_ENV_BYTES
        or _stat_stamp(actual) != _stat_stamp(after)
        or actual.st_ctime_ns != after.st_ctime_ns
    ):
        return None
    try:
        named_after = env_file.lstat()
    except OSError:
        return None
    if (
        not _ordinary_regular_file(named_after)
        or _stat_stamp(before) != _stat_stamp(named_after)
        or before.st_ctime_ns != named_after.st_ctime_ns
    ):
        return None
    return raw


def resolve_emitter_control_token_command(
    root: Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> str | None:
    """Read and validate ONLY ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` from ``<root>/service.env``.

    Fail-closed: returns ``None`` when ``service.env`` is absent, redirected,
    untrusted, unreadable, malformed, exceeds size/expansion bounds, lacks
    ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND``, references credential env keys,
    or declares an empty/unparseable command. Never executes the command, never
    logs its value, never copies plaintext ``AGENT_DISPATCH_CONTROL_TOKEN``,
    and never mutates ``base_env`` or ``os.environ``.
    """
    env_file = root / "service.env"
    raw_bytes = _read_trusted_service_env_bytes(env_file)
    if raw_bytes is None:
        return None
    windows = os.name == "nt"
    items = _parse_service_env_assignments(raw_bytes, windows=windows)
    if items is None:
        return None
    target_idx = -1
    for idx, (norm_key, _value) in enumerate(items):
        if norm_key == CONTROL_TOKEN_COMMAND_ENV:
            target_idx = idx
    if target_idx < 0:
        return None
    expanded: str | None = None
    if windows:
        needed_keys: set[str] = {CONTROL_TOKEN_COMMAND_ENV}
        needed_indices: list[int] = []
        for idx in range(target_idx, -1, -1):
            norm_key, raw_value = items[idx]
            if norm_key not in needed_keys:
                continue
            needed_keys.discard(norm_key)
            if _DISALLOWED_CREDENTIAL_REF_RE.search(raw_value):
                return None
            needed_indices.append(idx)
            for match in _WINDOWS_PERCENT_ENV_REFERENCE.finditer(raw_value):
                ref = match.group(1).upper()
                if ref in _DISALLOWED_COMMAND_EXPANSION_KEYS:
                    return None
                needed_keys.add(ref)
        needed_indices.reverse()
        source = os.environ if base_env is None else base_env
        scratch = {
            k.upper(): v
            for k, v in source.items()
            if k.upper() not in _DISALLOWED_COMMAND_EXPANSION_KEYS
        }
        scratch[INSTALL_DIR_ENV] = str(root)
        total_expanded_bytes = 0
        for idx in needed_indices:
            norm_key, raw_value = items[idx]
            val = _expand_windows_percent_bounded(
                raw_value, scratch, max_len=_MAX_EXPANDED_VALUE_LEN,
            )
            if val is None:
                return None
            encoded_len = _utf8_byte_length(val)
            if encoded_len is None:
                return None
            total_expanded_bytes += encoded_len
            if total_expanded_bytes > _MAX_TOTAL_EXPANDED_BYTES:
                return None
            scratch[norm_key] = val
            if idx == target_idx:
                expanded = val
    else:
        raw_target = items[target_idx][1]
        if _DISALLOWED_CREDENTIAL_REF_RE.search(raw_target):
            return None
        parsed = _parse_systemd_env_value(raw_target)
        if parsed is None or _DISALLOWED_CREDENTIAL_REF_RE.search(parsed):
            return None
        if len(parsed) > _MAX_EXPANDED_VALUE_LEN:
            return None
        encoded_len = _utf8_byte_length(parsed)
        if encoded_len is None or encoded_len > _MAX_TOTAL_EXPANDED_BYTES:
            return None
        expanded = parsed
    if not isinstance(expanded, str):
        return None
    cleaned = expanded.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\0")):
        return None
    try:
        argv = shlex.split(cleaned)
    except ValueError:
        return None
    return cleaned if (argv and argv[0].strip()) else None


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
