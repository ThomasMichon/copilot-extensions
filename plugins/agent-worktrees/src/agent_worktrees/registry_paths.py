"""Validated paths for agent-worktrees' coupled machine-local registries."""

from __future__ import annotations

import importlib.util
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar, cast

_Context = dict[str, Any]
_RequestKey = tuple[str | None, ...]
_Result = TypeVar("_Result")
_STATE_ROOT_REQUEST: ContextVar[tuple[_RequestKey, _Context | None] | None] = ContextVar(
    "_state_root_registry_request", default=None,
)
_REQUEST_ENV = (
    "COPILOT_EXTENSIONS_CONTEXT",
    "AGENT_WORKTREES_PAYLOAD_ROOT",
    "COPILOT_PLUGIN_ROOT",
    "AGENT_RT_ROOT",
    "AGENT_HOME",
    "HOME",
    "USERPROFILE",
)


class StateRootRequestRefused(ValueError):
    """A request's selected installation binding could not be preserved."""


def _request_key() -> _RequestKey:
    return tuple(os.environ.get(name) for name in _REQUEST_ENV)


def _request_context() -> _Context | None:
    request = _STATE_ROOT_REQUEST.get()
    if request is None:
        return None
    key, context = request
    if key != _request_key():
        raise StateRootRequestRefused("State-root request installation routing changed")
    return context


def _fresh_context() -> _Context:
    return cast(_Context, _helper().resolve_registry_context(
        payload_root=_payload_root(),
        environment=os.environ,
    ))


def _validated_request_context() -> _Context:
    try:
        return _fresh_context()
    except (OSError, ValueError, ImportError) as exc:
        raise StateRootRequestRefused("State-root request installation context refused") from exc


@contextmanager
def _state_root_request_scope() -> Iterator[None]:
    """Share one canonical binding only inside a guarded synchronous read."""
    if _STATE_ROOT_REQUEST.get() is not None:
        _request_context()
        yield
        return
    key = _request_key()
    context = (
        _validated_request_context()
        if os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
        else None
    )
    token = _STATE_ROOT_REQUEST.set((key, context))
    try:
        yield
    finally:
        _STATE_ROOT_REQUEST.reset(token)
        if key != _request_key():
            raise StateRootRequestRefused("State-root request installation routing changed")
        # Re-read canonical authority before allowing a result to escape.
        # No validated value survives this request, including on failure.
        if context is not None and _validated_request_context() != context:
            raise StateRootRequestRefused("State-root request installation authority changed")


def _legacy_root() -> Path:
    override = os.environ.get("AGENT_HOME", "").strip()
    if override:
        return (
            Path(override) / ".agent-worktrees"
        )  # marketplace-isolation: allow legacy-default registry root
    if sys.platform == "win32":
        home = Path(os.environ.get("USERPROFILE") or Path.home())
    else:
        home = Path.home()
    return home / ".agent-worktrees"  # marketplace-isolation: allow legacy-default registry root


def _payload_root() -> Path:
    for key in ("AGENT_WORKTREES_PAYLOAD_ROOT", "COPILOT_PLUGIN_ROOT"):
        raw = os.environ.get(key, "").strip()
        if raw:
            return Path(raw)
    root = Path(__file__).resolve().parents[2]
    if "COPILOT_EXTENSIONS_CONTEXT" in os.environ or (root / "plugin.json").is_file():
        return root
    # A stamped payload-dir can name a single-plugin snapshot, not its marketplace.
    manifest_path = _legacy_root() / "deploy-manifest.json"
    if not manifest_path.exists():
        return root
    if manifest_path.is_symlink():
        raise ValueError("agent-worktrees deploy manifest is a symlink")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("service") != "agent-worktrees":
        raise ValueError("agent-worktrees deploy manifest belongs to another plugin")
    source = manifest.get("source")
    payload = source.get("path") if isinstance(source, dict) else None
    if not isinstance(payload, str) or not Path(payload).is_absolute():
        raise ValueError("agent-worktrees deployed payload path must be absolute")
    return Path(payload)


def _helper() -> ModuleType:
    environment = Path(sys.prefix)
    slot = environment.parent if environment.name == ".venv" else environment
    bootstrap = slot / ".runtime-bootstrap"
    if bootstrap.is_symlink():
        raise ValueError("agent-worktrees installed registry bootstrap is a symlink")
    assets = Path(__file__).resolve().parent / "_runtime_assets" / "scripts"
    helper = (
        bootstrap / "registry_root.py" if bootstrap.is_dir()
        else assets / "registry_root.py" if assets.is_dir()
        else _payload_root() / "scripts" / "registry_root.py"
    )
    if not helper.is_file() or helper.is_symlink():
        raise ValueError("agent-worktrees registry-root helper is unavailable")
    spec = importlib.util.spec_from_file_location("_agent_worktrees_registry_root", helper)
    if spec is None or spec.loader is None:
        raise ValueError("agent-worktrees registry-root helper is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError, SyntaxError) as error:
        sys.modules.pop(spec.name, None)
        raise ValueError("agent-worktrees registry-root helper cannot be loaded") from error
    return module


def registry_root(legacy_root: Path | None = None) -> Path:
    """Return the only root authorized to hold config/projects/repos YAML."""
    from . import app_footprint

    app = app_footprint.current()
    if app is not None:
        return app.registry
    legacy = legacy_root or _legacy_root()
    context = _request_context()
    if not os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        return legacy
    if context is not None:
        return Path(context["pluginRoot"])
    return cast(Path, _helper().resolve_registry_root(
        legacy_root=legacy,
        payload_root=_payload_root(),
        environment=os.environ,
    ))


def installation_context() -> _Context | None:
    """Report this original decision, not complete acquisition by its helper."""
    from dropin_registry import ScanAuthority

    from . import config_acquisition as acquisition
    from .acquisition_report import observe

    try:
        context = _request_context()
        if not os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
            context = None
        elif context is not None:
            acquisition.opaque_source("installation-context-helper")
            context = deepcopy(context)
        else:
            acquisition.opaque_source("installation-context-helper")
            context = _helper().resolve_registry_context(
                payload_root=_payload_root(),
                environment=os.environ,
            )
    except Exception as error:
        acquisition.failed(
            acquisition.current_observations(), "installation-context", "installation-context",
            "installation-context-unavailable", type(error).__name__,
        )
        raise
    observe(
        acquisition.current_observations(), "installation-context", "installation-context", ScanAuthority.COMPLETE,
    )
    return context


_INSTALLATION_CONTEXT_OWNER = installation_context


def installation_context_call(callback: Callable[[], _Result]) -> _Result:
    """Keep the selected callback opaque when it is not the original owner."""
    from . import config_acquisition as acquisition

    try:
        return callback()
    finally:
        if callback is not _INSTALLATION_CONTEXT_OWNER:
            acquisition.failed(
                acquisition.current_observations(), "installation-context", "installation-context",
                "owner-coverage-unavailable", "selected installation-context callback is not the original owner",
            )


def registry_path(filename: str, *, legacy_root: Path | None = None) -> Path:
    """Return one file beneath the validated coupled-registry root."""
    return registry_root(legacy_root) / filename
