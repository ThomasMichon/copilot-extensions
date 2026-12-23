"""Discover repository `.agent-vault.json` anchors from machine-level repo config.

Reads ``~/.agent-worktrees/repos.yaml`` (and ``projects.yaml`` when present)
using only the Python standard library so both the live service/CLI and cold
payload activation can discover opted-in repositories without requiring a
``sessionStart`` hook, drop-in file, or Worktrees subprocess.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from configuration_layers import ConfigurationError, read_source

_REGISTRY_DIR = ".agent-worktrees"  # marketplace-isolation: allow registry
_SUITE_DIR = ".copilot-extensions"
_SUITE_HOME_ENV = "COPILOT_EXTENSIONS_HOME"
_REPOS_FILE = "repos.yaml"
_PROJECTS_FILE = "projects.yaml"
_REPO_CONFIG_NAME = ".agent-vault.json"
_PORTABLE_FIELDS = frozenset(
    {"enabled", "vault", "group", "cache_entries", "cache_manifests", "cache_maintenance"}
)
_NO_DISCOVERY_ENV = "AGENT_VAULT_NO_REPO_DISCOVERY"


@dataclass(frozen=True)
class DiscoveredVaultRepo:
    """One registered repository anchor carrying a readable ``.agent-vault.json``."""

    name: str
    path: Path
    repo_class: str
    adopted: bool
    enabled: bool
    values: dict[str, Any]


def _read_proc(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _container_root(mountinfo: str) -> bool:
    for line in mountinfo.splitlines():
        mount, separator, filesystem = line.partition(" - ")
        fields, kind = mount.split(), filesystem.split()
        if (
            separator
            and len(fields) > 4
            and fields[4] == "/"
            and kind
            and kind[0]
            in {
                "overlay",
                "fuse.overlayfs",
                "fuse-overlayfs",
                "fuse.fuse-overlayfs",
                "fuse.fuse.overlayfs",
            }
        ):
            return True
    return False


def detect_platform() -> str:
    """Classify execution roots identically to ``machine_transport.execution_platform``."""
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        if any(Path(marker).is_file() for marker in ("/.dockerenv", "/run/.containerenv")):
            return "linux"
        cgroup = _read_proc("/proc/1/cgroup")
        if any(tag in cgroup for tag in ("/docker", "/kubepods", "containerd", "/lxc", "libpod")):
            return "linux"
        uname = getattr(os, "uname", None)
        wsl_kernel = (
            "microsoft" in str(uname().release).casefold() if callable(uname) else False
        )
        if not wsl_kernel:
            wsl_kernel = "microsoft" in _read_proc("/proc/version").casefold()
        if not wsl_kernel or _container_root(_read_proc("/proc/self/mountinfo")):
            return "linux"
        private_cgroup = not cgroup.strip() or all(
            line.rsplit(":", 1)[-1] == "/" for line in cgroup.strip().splitlines()
        )
        if private_cgroup and not Path("/proc/sys/fs/binfmt_misc/WSLInterop").is_file():
            raise ValueError(
                "execution platform is unconfirmed: private WSL root lacks interop evidence"
            )
        return "wsl"
    return "linux"


def _strip_yaml_comment(line: str) -> str:
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
        index += 1
    return line


def _parse_yaml_scalar(raw: str) -> str | None:
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if value in ("null", "Null", "NULL", "~"):
        return None
    return value


def _split_yaml_mapping(line: str) -> tuple[str, str] | None:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == "\\" and quote == '"':
                continue
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char == ":" and (index + 1 == len(line) or line[index + 1].isspace()):
            key = _parse_yaml_scalar(line[:index])
            rest = line[index + 1 :].strip()
            return (key, rest) if isinstance(key, str) and key else None
    return None


def _split_yaml_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    start = 0
    quote = ""
    depth = 0
    index = 0
    while index < len(inner):
        char = inner[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char in ("{", "["):
            depth += 1
        elif char in ("}", "]"):
            depth -= 1
            if depth < 0:
                raise ConfigurationError("malformed YAML flow mapping")
        elif char == "," and depth == 0:
            items.append(inner[start:index])
            start = index + 1
        index += 1
    if quote or depth != 0:
        raise ConfigurationError("unterminated YAML flow mapping")
    tail = inner[start:]
    if tail.strip():
        items.append(tail)
    return items


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError(f"duplicate YAML/JSON mapping key: {key!r}")
        result[key] = value
    return result


def _parse_yaml_flow_mapping(text: str) -> dict[str, Any]:
    """Parse a JSON or YAML inline flow mapping such as ``{class: worktree, linux: /p}``."""
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        raise ConfigurationError("expected YAML flow mapping")
    try:
        loaded = json.loads(stripped, object_pairs_hook=_unique_pairs)
        if not isinstance(loaded, dict):
            raise ConfigurationError("YAML flow root must be a mapping")
        return loaded
    except json.JSONDecodeError:
        pass
    inner = stripped[1:-1].strip()
    if not inner:
        return {}
    result: dict[str, Any] = {}
    for raw_item in _split_yaml_flow_items(inner):
        item = raw_item.strip()
        if not item:
            continue
        pair = _split_yaml_mapping(item)
        if pair is None:
            raise ConfigurationError(f"malformed YAML flow entry: {item!r}")
        key, rest = pair
        if key in result:
            raise ConfigurationError(f"duplicate YAML flow mapping key: {key!r}")
        if key == "<<" or rest.startswith(("&", "*")):
            raise ConfigurationError(f"unsupported YAML anchor or alias in flow entry: {item!r}")
        if rest.startswith("{") and rest.endswith("}"):
            result[key] = _parse_yaml_flow_mapping(rest)
        elif rest.startswith("[") and rest.endswith("]"):
            result[key] = rest
        else:
            result[key] = _parse_yaml_scalar(rest)
    return result


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse the nested string-mapping subset used by ``repos.yaml``/``projects.yaml``."""
    stripped = text.strip()
    if not stripped:
        return {}
    lines = text.splitlines()
    started = False
    ended = False
    filtered: list[str] = []
    for raw_line in lines:
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        token = cleaned.strip()
        if not token:
            continue
        if token == "---":
            if started or filtered:
                raise ConfigurationError("multi-document YAML streams are not supported")
            started = True
            continue
        if token == "...":
            ended = True
            continue
        if ended:
            raise ConfigurationError("multi-document YAML streams are not supported")
        filtered.append(cleaned)
    if not filtered:
        return {}
    joined = "\n".join(filtered).strip()
    if joined.startswith("{"):
        return _parse_yaml_flow_mapping(joined)
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any] | list[Any], dict[str, Any] | None, str | None]] = [
        (-1, root, None, None)
    ]
    last_scalar: tuple[int, dict[str, Any], str, str] | None = None
    for cleaned in filtered:
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        content = cleaned[indent:]
        if content == "-" or content.startswith("- "):
            last_scalar = None
            while len(stack) > 1 and indent < stack[-1][0]:
                stack.pop()
            top_indent, top_container, parent_dict, parent_key = stack[-1]
            item_raw = content[2:].strip() if len(content) > 2 else ""
            item_value: Any = _parse_yaml_scalar(item_raw) if item_raw else None
            if isinstance(top_container, list):
                top_container.append(item_value)
                continue
            if (
                isinstance(top_container, dict)
                and not top_container
                and parent_dict is not None
                and parent_key is not None
                and indent >= top_indent
            ):
                seq: list[Any] = [item_value]
                parent_dict[parent_key] = seq
                stack[-1] = (indent, seq, parent_dict, parent_key)
                continue
            raise ConfigurationError(f"unexpected YAML block sequence item: {content!r}")
        if last_scalar is not None and indent > last_scalar[0]:
            s_indent, s_target, s_key, s_raw = last_scalar
            unclosed_double = s_raw.startswith('"') and not (len(s_raw) >= 2 and s_raw.endswith('"'))
            unclosed_single = s_raw.startswith("'") and not (len(s_raw) >= 2 and s_raw.endswith("'"))
            if unclosed_double or unclosed_single or _split_yaml_mapping(content) is None:
                merged_raw = f"{s_raw} {content}"
                s_target[s_key] = _parse_yaml_scalar(merged_raw)
                last_scalar = (s_indent, s_target, s_key, merged_raw)
                continue
        last_scalar = None
        pair = _split_yaml_mapping(content)
        if pair is None:
            raise ConfigurationError(f"malformed YAML line: {content!r}")
        key, rest = pair
        if key == "<<" or rest.startswith(("&", "*")):
            raise ConfigurationError(f"unsupported YAML anchor or alias: {content!r}")
        while len(stack) > 1 and (
            indent <= stack[-1][0] or not isinstance(stack[-1][1], dict)
        ):
            stack.pop()
        target = stack[-1][1]
        if not isinstance(target, dict):
            raise ConfigurationError(f"malformed YAML mapping target for key: {key!r}")
        if key in target:
            raise ConfigurationError(f"duplicate YAML mapping key: {key!r}")
        if rest == "":
            nested: dict[str, Any] = {}
            target[key] = nested
            stack.append((indent, nested, target, key))
        elif rest.startswith("{"):
            target[key] = _parse_yaml_flow_mapping(rest)
        elif rest.startswith("[") and rest.endswith("]"):
            target[key] = [
                _parse_yaml_scalar(item)
                for item in _split_yaml_flow_items(rest[1:-1])
                if item.strip()
            ]
        else:
            target[key] = _parse_yaml_scalar(rest)
            last_scalar = (indent, target, key, rest)
    return root


def _read_yaml_mapping(path: Path, *, strict: bool = True) -> dict[str, Any]:
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        if path.is_symlink() or not path.is_file():
            if strict:
                raise ConfigurationError(f"{path}: registry file must be an ordinary file")
            return {}
        return _parse_simple_yaml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ConfigurationError) as exc:
        if strict:
            raise ConfigurationError(f"{path}: unreadable or malformed registry: {exc}") from exc
        return {}


def _resolve_repo_path(
    name: str,
    entry: dict[str, Any],
    srcroot: dict[str, Any],
    plat: str,
    home: Path,
) -> Path | None:
    raw = entry.get(plat)
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip()
        if candidate.startswith("~/") or candidate.startswith("~\\"):
            return home / candidate[2:]
        return Path(candidate).expanduser()
    root = srcroot.get(plat)
    if isinstance(root, str) and root.strip():
        base_text = root.strip()
        base = home / base_text[2:] if base_text.startswith(("~/", "~\\")) else Path(base_text).expanduser()
        return base / name
    return None


def _active_footprint_registry(home: Path, *, check_env: bool = True) -> Path | None:
    """Return ``<suite>/registry`` when the active footprint registry has ``repos.yaml``."""
    suite_env = os.environ.get(_SUITE_HOME_ENV) if check_env else None
    suite_root = Path(suite_env).expanduser() if suite_env else (home / _SUITE_DIR)
    candidate = suite_root / "registry"
    repos_file = candidate / _REPOS_FILE
    if repos_file.exists() or repos_file.is_symlink():
        return candidate
    return None


def _registry_home(home_dir: Path | None = None, *, strict: bool = True) -> Path | None:
    if home_dir is not None:
        footprint = _active_footprint_registry(home_dir, check_env=False)
        if footprint is not None:
            return footprint
        return home_dir / _REGISTRY_DIR
    raw_context = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "")
    runtime_override = os.environ.get("AGENT_RT_ROOT") or os.environ.get("AGENT_VAULT_HOME")
    if not raw_context and runtime_override:
        own_candidate = Path(runtime_override)
        if (
            own_candidate.name == "agent-vault"
            and own_candidate.parent.name == "plugins"
            and own_candidate.parent.parent.parent.name == "marketplaces"
        ):
            raw_context = str(own_candidate / "install.json")
    if raw_context:
        from . import _peer_launch
        from .config import home_dir as vault_home_dir

        own_root = Path(runtime_override) if runtime_override else vault_home_dir()
        try:
            own = _peer_launch.validate_owner("agent-vault", own_root, raw_context)
        except Exception as exc:
            if strict:
                raise ConfigurationError(str(exc)) from exc
            return None
        return Path(own["cellRoot"]) / "plugins" / "agent-worktrees"
    explicit_aw = os.environ.get("AGENT_WORKTREES_HOME")
    if explicit_aw:
        return Path(explicit_aw)
    agent_home = os.environ.get("AGENT_HOME")
    if agent_home:
        return Path(agent_home).expanduser() / _REGISTRY_DIR
    home = Path.home()
    if runtime_override:
        own_root = Path(runtime_override)
        # The application footprint keeps the Worktrees registry beside its
        # applications: <suite>/apps/agent-vault -> <suite>/registry.
        if own_root.name == "agent-vault" and own_root.parent.name == "apps":
            return own_root.parent.parent / "registry"
        try:
            if Path(runtime_override).resolve().parent != home.resolve():
                return None
        except OSError:
            return None
    footprint = _active_footprint_registry(home)
    if footprint is not None:
        return footprint
    return home / _REGISTRY_DIR


def discover_registered_repos(
    home_dir: Path | None = None, *, strict: bool = True,
) -> list[DiscoveredVaultRepo]:
    """Walk registered repo anchors from ``repos.yaml`` and return valid vault configs."""
    if os.environ.get(_NO_DISCOVERY_ENV):
        return []
    reg_dir = _registry_home(home_dir, strict=strict)
    if reg_dir is None:
        return []
    home = home_dir if home_dir is not None else Path.home()
    registry = _read_yaml_mapping(reg_dir / _REPOS_FILE, strict=strict)
    repos = registry.get("repos")
    if not isinstance(repos, dict) or not repos:
        return []
    srcroot_raw = registry.get("srcroot")
    srcroot = srcroot_raw if isinstance(srcroot_raw, dict) else {}
    projects_doc = _read_yaml_mapping(reg_dir / _PROJECTS_FILE, strict=strict)
    projects_raw = projects_doc.get("projects")
    if projects_raw is not None and not isinstance(projects_raw, dict):
        if strict:
            raise ConfigurationError(
                f"{reg_dir / _PROJECTS_FILE}: 'projects' must be a mapping or null"
            )
        return []
    adopted_names = {
        str(name).casefold()
        for name in (projects_raw.keys() if isinstance(projects_raw, dict) else ())
    }
    plat = detect_platform()
    from .config import _validate_config_data

    discovered: list[DiscoveredVaultRepo] = []
    seen_paths: set[Path] = set()
    for raw_name, raw_entry in repos.items():
        if not isinstance(raw_entry, dict):
            continue
        name = str(raw_name)
        anchor = _resolve_repo_path(name, raw_entry, srcroot, plat, home)
        if anchor is None or not anchor.is_absolute():
            continue
        try:
            if anchor.is_symlink() or not anchor.is_dir():
                continue
            resolved = anchor.resolve()
        except OSError:
            continue
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        try:
            source = read_source(str(resolved), _REPO_CONFIG_NAME)
        except ConfigurationError:
            if strict:
                raise
            continue
        if source is None:
            continue
        raw_values = source.get("values")
        if not isinstance(raw_values, dict):
            if strict:
                raise ConfigurationError(
                    f"{resolved / _REPO_CONFIG_NAME}: top-level configuration must be an object"
                )
            continue
        disallowed = set(raw_values) - _PORTABLE_FIELDS
        if disallowed:
            if strict:
                raise ConfigurationError(
                    f"{resolved / _REPO_CONFIG_NAME}: discovered repository configuration "
                    "cannot replace native database or runtime custody"
                )
            continue
        values = {key: value for key, value in raw_values.items() if key in _PORTABLE_FIELDS}
        try:
            _validate_config_data(
                values, f"discovered repository vault configuration ({name})",
            )
        except (RuntimeError, ValueError) as exc:
            if strict:
                raise ConfigurationError(str(exc)) from exc
            continue
        enabled = values.get("enabled") is True
        repo_class = str(raw_entry.get("class") or "reference").strip().lower()
        discovered.append(
            DiscoveredVaultRepo(
                name=name,
                path=resolved,
                repo_class=repo_class,
                adopted=name.casefold() in adopted_names,
                enabled=enabled,
                values=values,
            )
        )
    discovered.sort(
        key=lambda item: (
            0 if item.adopted else (1 if item.repo_class == "knowledge" else 2),
            item.name.casefold(),
        )
    )
    return discovered


def discover_enabled_repos(
    home_dir: Path | None = None, *, strict: bool = True,
) -> list[DiscoveredVaultRepo]:
    """Return every registered repository anchor opting into vault, in canonical order."""
    try:
        candidates = discover_registered_repos(home_dir, strict=True)
    except ConfigurationError:
        if strict:
            raise
        return []
    return [repo for repo in candidates if repo.enabled]


def resolve_project_repo(
    project: str,
    home_dir: Path | None = None,
    *,
    strict: bool = True,
) -> DiscoveredVaultRepo:
    """Resolve one named opted-in repository from the active registry, failing closed."""
    clean = project.strip()
    if not clean:
        raise ConfigurationError("project selector must be a non-empty repository name")
    candidates = discover_registered_repos(home_dir, strict=strict)
    target = clean.casefold()
    for repo in candidates:
        if repo.name.casefold() == target:
            if not repo.enabled:
                raise ConfigurationError(
                    f"repository {repo.name!r} does not opt in to agent-vault (enabled != true)"
                )
            return repo
    known = ", ".join(repo.name for repo in candidates if repo.enabled) or "(none)"
    raise ConfigurationError(
        f"unknown or unconfigured project {project!r}; opted-in registered repositories: {known}"
    )


def ambiguous_enabled_repos(home_dir: Path | None = None) -> list[str]:
    """Return competing opted-in repo names when single-repo discovery is ambiguous."""
    enabled = discover_enabled_repos(home_dir, strict=False)
    if len(enabled) <= 1:
        return []
    if discover_enabled_repo(home_dir, strict=False) is not None:
        return []
    return [repo.name for repo in enabled]


def discover_enabled_repo(
    home_dir: Path | None = None, *, strict: bool = True,
) -> DiscoveredVaultRepo | None:
    """Return the unique registered repo enabling vault, or ``None`` if absent/ambiguous."""
    enabled = discover_enabled_repos(home_dir, strict=strict)
    if not enabled:
        return None
    if len(enabled) == 1:
        return enabled[0]
    adopted = [repo for repo in enabled if repo.adopted]
    if len(adopted) == 1:
        return adopted[0]
    if len(adopted) > 1:
        return None
    knowledge = [repo for repo in enabled if repo.repo_class == "knowledge"]
    if len(knowledge) == 1:
        return knowledge[0]
    return None


def discover_enabled_repo_root(
    home_dir: Path | None = None, *, strict: bool = True,
) -> Path | None:
    """Return the unique registered repo anchor enabling vault, or ``None`` if absent/ambiguous."""
    found = discover_enabled_repo(home_dir, strict=strict)
    return found.path if found is not None else None


def _can_discover_registered_fallback(cwd: str | None = None) -> bool:
    """Whether ambient discovery may consult the machine registry without overriding an owner."""
    from configuration_context import delivered_context

    from .configuration_scope import configuration_source as resident_configuration_source
    from .default_owner import configured_root
    from .invocation import configuration_root as invocation_configuration_root

    if invocation_configuration_root() is not None:
        return False
    directory = Path(cwd or resident_configuration_source() or os.getcwd()).absolute()
    if delivered_context(repository_root=directory) is not None:
        return False
    for parent in (directory, *directory.parents):
        candidate = parent / _REPO_CONFIG_NAME
        if candidate.exists() or candidate.is_symlink():
            return False
    if configured_root(strict=False) is not None:
        return False
    return True


def fallback_discovered_repo(
    cwd: str | None = None, *, strict: bool = True,
) -> DiscoveredVaultRepo | None:
    """Discover a unique opted-in anchor only when no explicit/caller owner exists."""
    if not _can_discover_registered_fallback(cwd):
        return None
    return discover_enabled_repo(strict=strict)


def has_native_selection(global_data: Mapping[str, Any]) -> bool:
    """Whether machine config or environment already selects a vault/db."""
    for key in ("default_vault", "kpdb"):
        value = global_data.get(key)
        if value is not None and str(value) != "":
            return True
    return bool(os.environ.get("AGENT_VAULT") or os.environ.get("KPDB"))


def has_extension_selection(ext_data: Mapping[str, Any] | None) -> bool:
    """Whether an extension already selects a vault or database."""
    if not ext_data:
        return False
    for key in ("vault", "kpdb"):
        value = ext_data.get(key)
        if value is not None and str(value) != "":
            return True
    return False


def eligible_discovered_repo(
    cwd: str | None,
    *,
    global_data: Mapping[str, Any],
    strict: bool = True,
) -> DiscoveredVaultRepo | None:
    """Return a discovered repo only when no machine or env selection applies."""
    if has_native_selection(global_data):
        return None
    return fallback_discovered_repo(cwd, strict=strict)


def has_multi_repo_opt_in(
    cwd: str | None = None,
    *,
    global_data: Mapping[str, Any],
    strict: bool = True,
) -> bool:
    """True when multiple registered repos opt in without an explicit owner or native selection."""
    if has_native_selection(global_data):
        return False
    if not _can_discover_registered_fallback(cwd):
        return False
    return len(discover_enabled_repos(strict=strict)) > 1
