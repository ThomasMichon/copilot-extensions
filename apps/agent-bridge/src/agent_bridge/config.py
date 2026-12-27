"""Configuration -- load and validate the active agent-bridge config.yaml."""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any, cast

import yaml
from agent_procutil import no_window_kwargs
from pydantic import ValidationError

from .install_paths import effective_config_dir, legacy_install_dir, normalized_path
from .models import RepoBridgeConfig, ServiceConfig
from .acp_defaults import (
    ACP_DEFAULTS_FILENAME as ACP_DEFAULTS_FILENAME,
    find_repo_root as find_repo_root,
    load_acp_defaults as load_acp_defaults,
    load_acp_defaults_file as _load_acp_defaults_file,
)
from .config_write import atomic_write_config, config_file_lock

log = logging.getLogger("agent-bridge")

#: In-repo agent-bridge config location, relative to a repo root.
CONFIG_FILENAME = "config.yaml"
CANONICAL_REPO_CONFIG_DIR = Path(".copilot-extensions") / "agent-bridge"
REPO_CONFIG_RELPATH = str(CANONICAL_REPO_CONFIG_DIR / CONFIG_FILENAME)
LEGACY_REPO_CONFIG_RELPATH = (
    ".agent-bridge/config.yaml"  # marketplace-isolation: allow legacy-compatibility
)
MARKETPLACE_OVERLAYS_DIR = CANONICAL_REPO_CONFIG_DIR / "marketplaces"
INSTALLATION_CONTEXT_ENV = "COPILOT_EXTENSIONS_CONTEXT"


def config_dir() -> Path:
    """Resolve the agent-bridge config/state directory."""
    d = effective_config_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_db_path(root: Path | None = None) -> Path:
    """Default SQLite path under the current config/state root."""
    return (root or config_dir()) / "sessions.db"


def _uses_legacy_db_path(raw: object) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    return normalized_path(Path(raw).expanduser()) == normalized_path(
        legacy_install_dir() / "sessions.db"
    )


def _normalize_service_config(data: dict[str, object], *, root: Path) -> dict[str, object]:
    normalized = dict(data)
    if not normalized.get("db_path") or _uses_legacy_db_path(normalized.get("db_path")):
        normalized["db_path"] = str(default_db_path(root))
    return normalized


def _deep_merge_dicts(
    base: dict[str, object], override: dict[str, object]
) -> dict[str, object]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(
                cast(dict[str, object], merged[key]),
                value,
            )
        else:
            merged[key] = value
    return merged


def _load_installation_context() -> dict[str, object] | None:
    raw = os.environ.get(INSTALLATION_CONTEXT_ENV, "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("{"):
            value = json.loads(raw)
        else:
            value = json.loads(Path(raw).expanduser().read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _installation_marketplace_id() -> str | None:
    context = _load_installation_context()
    if context is None:
        return None
    marketplace_id = context.get("marketplaceId")
    if not isinstance(marketplace_id, str) or not marketplace_id.strip():
        return None
    return marketplace_id.strip()


def _repo_base_config_path(repo_root: Path) -> Path | None:
    for candidate in (
        repo_root / CANONICAL_REPO_CONFIG_DIR / CONFIG_FILENAME,
        repo_root / LEGACY_REPO_CONFIG_RELPATH,
    ):
        if candidate.exists():
            return candidate
    return None


def _repo_marketplace_overlay_path(repo_root: Path) -> Path | None:
    marketplace_id = _installation_marketplace_id()
    if not marketplace_id:
        return None
    candidate = (
        repo_root / MARKETPLACE_OVERLAYS_DIR / marketplace_id / CONFIG_FILENAME
    )
    return candidate if candidate.exists() else None


def _repo_config_layers(repo_root: Path) -> list[Path]:
    layers: list[Path] = []
    base = _repo_base_config_path(repo_root)
    if base is not None:
        layers.append(base)
    overlay = _repo_marketplace_overlay_path(repo_root)
    if overlay is not None:
        layers.append(overlay)
    return layers


def load_config(*, strict: bool = False) -> ServiceConfig:
    """Load config from YAML, falling back to defaults."""
    root = config_dir()
    cfg_path = root / "config.yaml"
    if cfg_path.exists():
        data = None
        telemetry_invalid = False
        try:
            data = yaml.safe_load(cfg_path.read_text())
            data = {} if data is None else data
            if not isinstance(data, dict):
                raise ValueError("agent-bridge configuration must be a mapping")
            # Lazy schema migration (in memory, never persists / never raises) so
            # a still-old config.yaml loads at the current shape before an
            # install/update has rewritten it on disk.
            from . import config_migrations

            data = config_migrations.migrate_loaded(data)
            if isinstance(data, dict):
                value = data.get("consumer_telemetry_harnesses")
                if value is not None and not (
                    type(value) is dict
                    and all(type(key) is str and type(root) is str for key, root in value.items())
                ):
                    data = {**data, "consumer_telemetry_harnesses": {}}
                    telemetry_invalid = True
                data = _normalize_service_config(data, root=root)
            return _remember_session_modes(
                ServiceConfig(**cast(dict[str, Any], data)), telemetry_invalid=telemetry_invalid,
            )
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError(
                "Cannot establish preference authority from configuration; "
                "refusing caller-settings fallback"
            ) from exc
        except Exception as exc:
            if strict:
                raise ValueError("Invalid service configuration; refusing preference fallback") from exc
            if isinstance(data, dict) and "windows_scheduled_task" in data:
                raise ValueError(
                    "Invalid Windows scheduling configuration; refusing configuration fallback"
                ) from exc
            if isinstance(data, dict) and "session_modes" in data:
                raise ValueError(
                    "Invalid session_modes configuration; refusing preference fallback"
                ) from exc
            if isinstance(data, dict) and "acp_defaults" in data:
                raise ValueError(
                    "Invalid acp_defaults configuration; refusing preference fallback"
                ) from exc
            if isinstance(exc, ValidationError) and any(
                error["loc"] and str(error["loc"][0]).startswith("remote_acp")
                for error in exc.errors()
            ):
                raise ValueError(
                    "Invalid remote ACP configuration; refusing configuration fallback",
                ) from None
            if isinstance(data, dict) and (
                "local_execution_space" in data or "topologies" in data
            ):
                kind = "bridge"
                if isinstance(exc, ValidationError) and any(
                    error["loc"] and error["loc"][0] in {"local_execution_space", "topologies"}
                    for error in exc.errors()
                ):
                    kind = "execution-space or topology"
                raise ValueError(f"Invalid {kind} configuration; refusing identity fallback") from exc
            if isinstance(data, dict) and any(str(key).startswith("remote_acp") for key in data):
                raise ValueError(
                    "Invalid remote ACP configuration; refusing configuration fallback",
                ) from None
            if isinstance(data, dict) and (
                "federation" in data or "federated_endpoint" in data or "hub" in data
            ):
                raise ValueError(
                    "Invalid federation configuration; refusing configuration fallback",
                ) from None
            if (
                not isinstance(data, dict)
                or ("preference_source" in data and data["preference_source"] != "caller-settings")
            ):
                raise ValueError(
                    "Invalid explicit preference policy; refusing caller-settings fallback"
                ) from exc
            log.warning("Failed to parse %s, using defaults", cfg_path)
            if isinstance(data, dict) and data.get("consumer_telemetry_harnesses") is not None:
                return _remember_session_modes(ServiceConfig(
                    db_path=str(default_db_path(root)), consumer_telemetry_harnesses={},
                ), telemetry_invalid=True)
    return _remember_session_modes(ServiceConfig(
        db_path=str(default_db_path(root)),
    ))


def _remember_session_modes(
    cfg: ServiceConfig, *, telemetry_invalid: bool = False,
) -> ServiceConfig:
    setattr(cfg, "_session_modes_at_load", cfg.session_modes.model_copy(deep=True))
    if telemetry_invalid:
        setattr(cfg, "_consumer_telemetry_invalid", True)
    return cfg


def load_repo_bridge_config(repo_root: Path) -> RepoBridgeConfig | None:
    """Load a repo's in-repo agent-bridge config.

    Reads the canonical
    ``<repo>/.copilot-extensions/agent-bridge/config.yaml`` first, falls back to
    legacy ``<repo>/.agent-bridge/config.yaml``, and merges an explicit
    marketplace overlay from
    ``<repo>/.copilot-extensions/agent-bridge/marketplaces/<marketplace-id>/config.yaml``
    on top when present. Returns ``None`` only when no layer exists; an invalid
    or unavailable existing layer refuses authority fallback.
    """
    root = Path(repo_root).expanduser()
    layers = _repo_config_layers(root)
    from .configuration import ordinary_layers

    ordinary = ordinary_layers(root)
    if not layers and ordinary is None:
        return None
    try:
        merged: dict[str, object] = {}
        for path in layers:
            data = yaml.safe_load(path.read_text())
            data = {} if data is None else data
            if not isinstance(data, dict):
                raise ValueError("in-repository configuration must be a mapping")
            if "preference_source" in data:
                raise ValueError("repo preference policy belongs in default_env")
            merged = _deep_merge_dicts(merged, data)
        config = RepoBridgeConfig(**cast(dict[str, Any], merged))
        if ordinary is not None:
            from configuration_layers import compose

            context, records = ordinary
            result = compose(context, records)
            from .configuration import PROTECTED_ENV

            result["values"]["default_env"].update({
                key: value for key, value in config.default_env.items() if key in PROTECTED_ENV
            })
            config = config.model_copy(update=result["values"])
            object.__setattr__(config, "_ordinary_layers", ordinary)
            object.__setattr__(config, "_configuration_provenance", result["provenance"])
        from agent_remote_driver.session_preferences import SOURCE_ENV, SOURCES

        if SOURCE_ENV in config.default_env and config.default_env[SOURCE_ENV] not in SOURCES:
            raise ValueError("unsupported preference_source")
        return config
    except Exception as exc:
        raise ValueError(
            "Invalid or unavailable in-repository preference configuration; "
            "refusing authority fallback"
        ) from exc


def load_or_create_auth_token() -> str:
    """Load the bearer token, generating one on first run."""
    auth_path = config_dir() / "auth.yaml"
    if auth_path.exists():
        try:
            data = yaml.safe_load(auth_path.read_text()) or {}
            token = data.get("token")
            if token:
                return str(token)
        except Exception:
            log.warning("Failed to parse %s, regenerating token", auth_path)

    # Generate a new token
    token = secrets.token_urlsafe(32)
    auth_path.write_text(yaml.dump({"token": token}, default_flow_style=False))
    # Restrict permissions (best-effort on Windows)
    try:
        auth_path.chmod(0o600)
    except OSError:
        pass
    log.info("Generated new auth token at %s", auth_path)
    return token


def write_default_config(cfg: ServiceConfig) -> Path:
    """Write a default config.yaml if none exists. Returns the path."""
    cfg_path = config_dir() / "config.yaml"
    with config_file_lock(cfg_path):
        if not cfg_path.exists():
            atomic_write_config(cfg_path, cfg.model_dump(exclude_defaults=False), expected=None)
            log.info("Wrote default config to %s", cfg_path)
    return cfg_path


def save_config(cfg: ServiceConfig) -> Path:
    """Serialize a native save without overwriting a concurrent mode preference."""
    cfg_path = config_dir() / "config.yaml"
    with config_file_lock(cfg_path):
        before = cfg_path.read_bytes() if cfg_path.exists() else None
        baseline = getattr(cfg, "_session_modes_at_load", None)
        if before is not None and (
            baseline is not None or "session_modes" not in cfg.model_fields_set
        ):
            latest = load_config(strict=True).session_modes
            if baseline is None:
                cfg.session_modes = latest
            elif latest != baseline:
                if cfg.session_modes != baseline:
                    raise ValueError("session_modes changed concurrently; reload before saving")
                cfg.session_modes = latest
        atomic_write_config(cfg_path, cfg.model_dump(exclude_defaults=False), expected=before)
        _remember_session_modes(cfg)
    return cfg_path


# One-time config migrations, each guarded by a marker file under
# ``<config dir>/.migrations`` so it applies exactly once per machine even though
# ``load_config`` runs on every daemon start. Keyed by a stable name; add new
# migrations as new markers.
_MIGRATION_DIR = ".migrations"


def migrate_config(cfg: ServiceConfig) -> ServiceConfig:
    """Apply one-time config migrations; persist + return the updated config.

    Each migration is guarded by its **own** marker file under
    ``<config dir>/.migrations`` so it applies exactly once per machine even
    though ``load_config`` runs on every daemon start, and a deliberate operator
    override set *after* a migration sticks (the marker prevents re-flipping).

    **idle_reap_default_on:** The idle-session reaper (#1826) is now armed by
    default (``idle_reap_ttl_seconds`` model default ``0 -> 600``) -- the natural
    complement to always-on Session Hosts, so an idle Session Host child
    can't leak indefinitely if a consumer crashes or forgets to ``DELETE`` its
    session. A machine still carrying the OLD explicit ``idle_reap_ttl_seconds:
    0`` (full-serialization writer) adopts the armed default **once**; a
    deliberate ``0`` set *after* this migration sticks.

    (The former ``session_host_default_on`` value-migration is retired: Session
    Hosts are now the *only* mode -- the ``session_host_enabled`` toggle was
    removed -- so a persisted ``session_host_enabled: false`` is simply ignored
    on load and dropped on the next full config save. See dotfiles#1478.)
    """
    root = config_dir()
    cfg_path = root / CONFIG_FILENAME
    marker = root / _MIGRATION_DIR / "idle_reap_default_on"
    with config_file_lock(cfg_path):
        before = cfg_path.read_bytes() if cfg_path.exists() else None
        if before is not None:
            cfg = load_config()
            if not cfg_path.exists() or cfg_path.read_bytes() != before:
                raise ValueError("configuration changed during migration; retry")
        if marker.exists():
            return cfg
        if cfg.idle_reap_ttl_seconds == 0:
            data = (
                yaml.safe_load(before)
                if before is not None
                else cfg.model_dump(exclude_defaults=False)
            )
            if not isinstance(data, dict):
                raise ValueError("agent-bridge configuration must be a mapping")
            data["idle_reap_ttl_seconds"] = 600
            atomic_write_config(cfg_path, data, expected=before)
            cfg = cfg.model_copy(update={"idle_reap_ttl_seconds": 600})
            log.info(
                "Config migration: idle_reap_ttl_seconds 0 -> 600 "
                "(idle-session reaper is now armed by default)"
            )
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("applied\n", encoding="utf-8")
        return cfg


def _state_root_machines_yaml(repo: Path) -> str | None:
    """Resolve the bound knowledge repo's ``machines.yaml`` (the knowledge overlay).

    The citadel E1e **knowledge overlay** (config-graft, #947): a stateless
    harness carries no ``machines.yaml`` of its own -- machine topology is personal
    reference config that lives in the bound knowledge repo. This asks
    ``agent-worktrees state-root`` (run with cwd=repo) only to LOCATE the knowledge
    checkout -- the config-READ axis, distinct from where personal state is
    written -- then searches the conventional ``machines.yaml`` locations under it.

    Best-effort + fail-open: a missing ``agent-worktrees`` binstub, a
    non-stateless / unbound repo, or any error yields ``None`` (the caller then
    raises its normal "no machines.yaml" error). Never raises.
    """
    import json
    import shutil
    import subprocess

    exe = shutil.which("agent-worktrees")  # marketplace-isolation: allow agent-worktrees-management
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "state-root", "--json"], cwd=str(repo),
            capture_output=True, text=True, timeout=20,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    # Only graft when the launch repo actually requires an external state root
    # (a stateless harness); a self-hosted repo resolves to itself and must not
    # be redirected.
    if not data.get("requires_external") or not data.get("bound"):
        return None
    root = data.get("state_root")
    if not root:
        return None
    kroot = Path(root)
    for candidate in [
        kroot / "machines.yaml",
        kroot / ".agent-worktrees" / "machines.yaml",  # marketplace-isolation: allow registry
        kroot / "config" / "machines.yaml",
    ]:
        if candidate.is_file():
            return str(candidate)
    return None


def _canonical_repo_root(repo: Path) -> Path:
    """Return a linked worktree's stable anchor, or ``repo`` unchanged.

    Topology profiles outlive individual worktrees. Persisting a path beneath a
    linked worktree therefore guarantees a stale profile once that worktree is
    removed. Git's common directory identifies the anchor without requiring
    agent-worktrees to be installed.
    """
    import shutil
    import subprocess

    git = shutil.which("git")
    if not git:
        return repo
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    try:
        top_proc = subprocess.run(
            [git, "-C", str(repo), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10, env=environment,
            **no_window_kwargs(),
        )
        if top_proc.returncode != 0 or not (top_proc.stdout or "").strip():
            return repo
        if Path(top_proc.stdout.strip()).resolve() != repo:
            return repo
        common_proc = subprocess.run(
            [git, "-C", str(repo), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=10, env=environment,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return repo
    if common_proc.returncode != 0 or not (common_proc.stdout or "").strip():
        return repo

    common = Path(common_proc.stdout.strip())
    if not common.is_absolute():
        common = repo / common
    common = common.resolve()
    if common.name != ".git":
        return repo

    anchor = common.parent.resolve()
    if anchor == repo:
        return repo
    try:
        root_proc = subprocess.run(
            [git, "-C", str(anchor), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10, env=environment,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return repo
    if root_proc.returncode != 0 or not (root_proc.stdout or "").strip():
        return repo
    if Path(root_proc.stdout.strip()).resolve() != anchor:
        return repo

    log.info("Canonicalized linked worktree %s to anchor %s", repo, anchor)
    return anchor


def adopt_topology(
    profile_name: str,
    repo_path: str,
    machines_yaml: str | None = None,
    agents_config: str | None = None,
) -> ServiceConfig:
    """Add or update a topology profile pointing to a repo's config files.

    Auto-discovers machines.yaml at conventional locations. The agent roster is
    **derived** from topology (machines.yaml + related.yaml), so ``acp-agents.json``
    is no longer auto-discovered; an explicit ``agents_config`` is still honored
    as a deprecated override.

    Returns the updated ServiceConfig (already saved to disk).
    """
    from .models import TopologyProfile

    requested_repo = Path(repo_path).resolve()
    if not requested_repo.is_dir():
        raise FileNotFoundError(f"Repo path does not exist: {requested_repo}")
    repo = _canonical_repo_root(requested_repo)

    # Auto-discover machines.yaml -- conventional in-repo locations first, then
    # the knowledge overlay (a stateless harness carries no machines.yaml of its
    # own; machine topology is personal config in the bound knowledge repo --
    # citadel E1e, #947). The .agent-worktrees/ location is the canonical one (#950).
    if not machines_yaml:
        for candidate in [
            repo / "machines.yaml",
            repo / ".agent-worktrees" / "machines.yaml",  # marketplace-isolation: allow registry
            repo / "config" / "machines.yaml",
        ]:
            if candidate.is_file():
                machines_yaml = str(candidate)
                break

    # Knowledge-overlay fallback: when the repo itself has no machines.yaml but
    # is a stateless harness bound to a knowledge repo, resolve the knowledge
    # repo's machines.yaml (the config-graft READ axis; the state-root resolver is
    # only reused to LOCATE the knowledge checkout). Best-effort; a missing binstub
    # / unbound harness just leaves machines_yaml unset and the FileNotFoundError
    # below fires.
    if not machines_yaml:
        machines_yaml = _state_root_machines_yaml(repo)

    # acp-agents.json auto-discovery is retired -- the roster is derived from
    # machines.yaml (+ related.yaml). An explicit agents_config is still honored
    # (deprecated back-compat) but never auto-discovered.

    if not machines_yaml:
        canonical_note = (
            f" (canonicalized from linked worktree {requested_repo})"
            if repo != requested_repo
            else ""
        )
        raise FileNotFoundError(
            f"No machines.yaml found in {repo}{canonical_note}. "
            "Specify it explicitly with --machines-yaml."
        )

    # Validate discovered paths
    if machines_yaml and not Path(machines_yaml).is_file():
        raise FileNotFoundError(f"machines_yaml not found: {machines_yaml}")
    if agents_config and not Path(agents_config).is_file():
        raise FileNotFoundError(f"agents_config not found: {agents_config}")

    # Normalize to forward slashes for cross-platform config portability
    if machines_yaml:
        machines_yaml = str(Path(machines_yaml).resolve()).replace("\\", "/")
    if agents_config:
        agents_config = str(Path(agents_config).resolve()).replace("\\", "/")

    with config_file_lock(config_dir() / CONFIG_FILENAME):
        cfg = load_config()
        cfg.topologies[profile_name] = TopologyProfile(
            machines_yaml=machines_yaml,
            agents_config=agents_config,
            source_repo=str(repo),
        )
        save_config(cfg)
    return cfg


def remove_topology(profile_name: str) -> ServiceConfig:
    """Remove a topology profile. Raises KeyError if not found."""
    with config_file_lock(config_dir() / CONFIG_FILENAME):
        cfg = load_config()
        if profile_name not in cfg.topologies:
            raise KeyError(f"Topology profile '{profile_name}' not found")
        del cfg.topologies[profile_name]
        save_config(cfg)
    return cfg


def validate_config() -> list[str]:
    """Validate the current config. Returns a list of issues (empty = OK)."""
    issues: list[str] = []
    cfg = load_config()

    if not cfg.topologies:
        issues.append("No topology profiles configured")

    for name, profile in cfg.topologies.items():
        if profile.machines_yaml and not Path(profile.machines_yaml).expanduser().is_file():
            from .topology import retired_machines_yaml_hint

            issues.append(
                f"topologies.{name}.machines_yaml: file not found: {profile.machines_yaml}"
                f"{retired_machines_yaml_hint(profile.machines_yaml, name)}"
            )
        if profile.agents_config and not Path(profile.agents_config).expanduser().is_file():
            issues.append(f"topologies.{name}.agents_config: file not found: {profile.agents_config}")
        if not profile.machines_yaml and not profile.agents_config:
            issues.append(f"topologies.{name}: no machines_yaml or agents_config configured")

    db_path = Path(cfg.db_path).expanduser()
    if not db_path.parent.is_dir():
        issues.append(f"db_path parent directory does not exist: {db_path.parent}")

    acp_defaults_path = config_dir() / ACP_DEFAULTS_FILENAME
    if acp_defaults_path.is_file():
        try:
            _load_acp_defaults_file(acp_defaults_path)
        except Exception as exc:
            issues.append(f"{ACP_DEFAULTS_FILENAME}: invalid ACP defaults: {exc}")

    return issues
