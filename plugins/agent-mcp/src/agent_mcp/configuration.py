"""Ordinary MCP timing preferences; credential/server/tool declarations remain native."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol, cast

import yaml
from configuration_context import context_from_owner, delivered_context, read_owner_context, ready_owner_prefix
from configuration_context.footprint import (
    application_root, retained_runtime_sdk, same_owner, worktrees_runtime_root,
)
from configuration_layers import Composition, ConfigurationError, Document, Layer, LayerOwner, compose, read_source

from . import _peer_launch as _peer_launch
from .config_routing import _deep_merge
from .home import default_home_dir

if TYPE_CHECKING:
    from .config import BridgeConfig

FIELDS = {"timeout", "retries", "idle_timeout"}
RELPATH = Path(".copilot-extensions") / "agent-mcp" / "bridges"

class MCPComposition(Composition, total=False):
    native_selectors: dict[str, str]


class ConfigurationMetadata(Protocol):
    configuration_provenance: dict[str, LayerOwner]
    configuration_selectors: dict[str, str]


def load_readiness_config(name_or_path: str) -> BridgeConfig:
    """Validate native declarations without selecting a caller's repository preferences."""
    from . import config as native

    path = native.resolve_config_path(name_or_path)
    data = native._read_file(path)
    machine = native._machine_overlay(data, path)
    return native.parse_config(_deep_merge(data, machine), name=path.stem, source_path=path)


def load_native_config(
    name_or_path: str, *, repository_root: Path | None = None,
) -> BridgeConfig:
    """Keep public loader callbacks native and late-bound during composition."""
    from . import config as native

    path = native.resolve_config_path(name_or_path, repository_root=repository_root)
    data = native._read_file(path)
    machine = native._machine_overlay(data, path)
    ordinary = compose_preferences(data, path, machine, repository_root=repository_root)
    data = _deep_merge(data, machine)
    if ordinary is not None:
        data.update(ordinary["values"])
    config = native.parse_config(data, name=path.stem, source_path=path)
    if ordinary is not None:
        metadata = cast(ConfigurationMetadata, config)
        metadata.configuration_provenance = ordinary["provenance"]
        metadata.configuration_selectors = ordinary.get("native_selectors", {})
    return config


def _owner_peer_and_resolver(application: Path | None) -> tuple[Path, Path | None] | None:
    if application is not None:
        # The application footprint's owner is the sibling Worktrees application,
        # resolved through the executing slot's retained helper.
        return worktrees_runtime_root(application), retained_runtime_sdk()
    legacy = Path.home() / ".agent-mcp"
    prefix_root = Path(sys.prefix)
    slot = prefix_root.parent if prefix_root.name == ".venv" else prefix_root
    running_legacy_slot = (
        slot.parent.name == "versions"
        and slot.parent.parent.resolve() == legacy.resolve()
        and Path(__file__).resolve().is_relative_to(prefix_root.resolve())
    )
    override = os.environ.get("AGENT_RT_ROOT")
    if override or not running_legacy_slot:
        if Path(override or default_home_dir()).resolve() != legacy.resolve():
            return None
    path = legacy / "scripts" / "versioned_runtime.py"
    if running_legacy_slot:
        # New installs retain the canonical helper with the executing generation,
        # even when ordinary data has switched to the application footprint.
        retained = slot / ".runtime-bootstrap" / "versioned_runtime.py"
        if retained.is_file():
            path = retained
    return Path.home() / ".agent-worktrees", path


def _legacy_report(root: Path) -> dict[str, object] | None:
    selected = _owner_peer_and_resolver(application_root("agent-mcp", origin=__file__))
    if selected is None or not selected[0].is_dir():
        return None
    peer, path = selected
    if (peer / ".installation-ownership.json").exists():
        raise _peer_launch.ContextRefused("legacy configuration owner has installation-cell ownership")
    if path is None or not path.is_file():
        return None
    from configuration_context.readiness import qualify_resolver

    qualify_resolver(path, "agent-mcp", "agent_mcp")
    resolver = _peer_launch._load_primitive(path, "_mcp_configuration_runtime")
    prefix = ready_owner_prefix(peer, "agent_worktrees", resolver=resolver.resolve_python)
    if not prefix:
        return None
    environment = _peer_launch.legacy_peer_environment(dict(os.environ))
    environment.pop("AGENT_CONFIGURATION_CONTEXT", None)
    return read_owner_context(
        prefix, root,
        environment=environment,
    )


def _checked_report(
    report: dict[str, object] | None, own: Mapping[str, str] | None,
) -> dict[str, object] | None:
    if report is not None and own is not None and (
        context_from_owner(report)["installation_cell"] != str(own["cellRoot"])
    ):
        raise ConfigurationError("MCP configuration belongs to another installation cell")
    return report


def owner_report(root: Path) -> dict[str, object] | None:
    own_root = Path(os.environ.get("AGENT_RT_ROOT") or default_home_dir())
    raw = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "")
    if not raw and (
        own_root.name == "agent-mcp" and own_root.parent.name == "plugins"
        and own_root.parent.parent.parent.name == "marketplaces"
    ):
        raw = str(own_root / "install.json")
    own = None
    if raw:
        own = _peer_launch.validate_owner("agent-mcp", own_root, raw)
    report = delivered_context(repository_root=root)
    if report is not None:
        _checked_report(report, own)
        if own is not None:
            return report
        fresh = _legacy_report(root)
        if fresh is None or not same_owner(context_from_owner(fresh), context_from_owner(report)):
            raise ConfigurationError("delivered configuration has no matching qualified owner")
        return fresh
    if own is None:
        return _legacy_report(root)
    peer = Path(own["cellRoot"]) / "plugins" / "agent-worktrees"
    try:
        peer.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ConfigurationError("optional Worktrees installation could not be inspected") from error
    return _checked_report(read_owner_context(
        _peer_launch.launch_prefix("agent-mcp", Path(own["pluginRoot"]), raw, "agent-worktrees"),
        root, environment=os.environ.copy(),
    ), own)


def _ordinary(raw: Mapping[str, object]) -> dict[str, int | float]:
    values: dict[str, int | float] = {}
    for key, raw_value in raw.items():
        if key not in FIELDS:
            continue
        numeric = cast("str | int | float", raw_value)
        value = int(numeric) if key == "retries" else float(numeric)
        if key == "retries" and value < 0:
            raise ValueError("MCP ordinary retries must be a nonnegative integer")
        if key == "timeout" and value <= 0:
            raise ValueError("MCP ordinary timeout must be positive")
        values[key] = value
    return values


def _source(root: str, relative: Path) -> Document | None:
    if not Path(root).exists():
        return None
    for extension in (".yaml", ".yml", ".json"):
        document = read_source(root, str(relative) + extension, parser=yaml.safe_load)
        if document is not None:
            if not isinstance(document["values"], dict) or set(document["values"]) - FIELDS:
                raise ValueError("portable MCP timing overrides cannot change server, auth or tool policy")
            return document
    return None


def compose_preferences(
    data: dict[str, object], selected_path: Path, machine_values: dict[str, object], *,
    repository_root: Path | None = None,
) -> MCPComposition | None:
    from .config import _overlay_id

    report = owner_report(repository_root if repository_root is not None else Path.cwd())
    if report is None:
        return None
    context = context_from_owner(report)
    bridge_id = _overlay_id(data, selected_path)
    # ID is a native selector, never a path fragment supplied unchecked.
    relative = RELPATH / bridge_id
    layers: list[Layer] = [{
        "id": "mcp-defaults", "tier": "defaults", "origin": "defaults",
        "values": {"timeout": 30.0, "retries": 1, "idle_timeout": 300.0},
    }, {
        "id": "mcp-selected-declaration", "tier": "repository", "origin": "base",
        "repository_id": context["repository_id"], "values": _ordinary(data),
    }]
    sources = [(context["base_root"], "repository", "base")]
    if context["binding"] == "bound":
        sources.append((context["knowledge_root"], "repository", "knowledge"))
    machine_root = report.get("repository_machine_root")
    if isinstance(machine_root, str) and machine_root:
        sources.append((machine_root, "repository_machine", "repository_machine"))
    for root, tier, origin in sources:
        document = _source(root, relative)
        if document is None:
            continue
        layer: Layer = {
            "id": f"mcp-{origin}", "tier": tier, "origin": origin,
            "repository_id": context["repository_id"],
            "values": _ordinary(document["values"]), "source": document["source"],
        }
        if tier == "repository_machine":
            layer["execution_machine"] = context["execution_machine"]
            layer["installation_cell"] = context["installation_cell"]
        layers.append(layer)
    layers.append({
        "id": "mcp-native-machine-override", "tier": "machine", "origin": "local_machine",
        "execution_machine": context["execution_machine"],
        "installation_cell": context["installation_cell"], "values": _ordinary(machine_values),
    })
    result = cast(MCPComposition, compose(context, layers))
    # Invocation environment remains outside the portable tiers.
    if "idle_timeout" not in data and not any(
        "idle_timeout" in layer["values"] for layer in layers[2:]
    ) and "AGENT_MCP_BRIDGE_IDLE_TIMEOUT" in os.environ:
        result["values"].pop("idle_timeout", None)
        result["provenance"].pop("/idle_timeout", None)
        result["native_selectors"] = {"idle_timeout": "AGENT_MCP_BRIDGE_IDLE_TIMEOUT"}
    return result
