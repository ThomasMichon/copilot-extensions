#!/usr/bin/env python3
"""Resolve the agent-worktrees registry root without ambient-root fallback."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import sys
from pathlib import Path
from types import CodeType, ModuleType
from typing import Any, Mapping

_PLUGIN_ID = "agent-worktrees"
_PAYLOAD_ROOT_KEYS = ("AGENT_WORKTREES_PAYLOAD_ROOT", "COPILOT_PLUGIN_ROOT")


class RegistryRootError(ValueError):
    """The selected installation context cannot own registry access."""


def _legacy_home(environment: Mapping[str, str]) -> Path:
    override = environment.get("AGENT_HOME", "").strip()
    if override:
        return Path(override)
    # sys.platform avoids platform.system(), which queries WMI on Windows.
    if sys.platform == "win32":
        return Path(environment.get("USERPROFILE") or Path.home())
    return Path(environment.get("HOME") or Path.home())


def _payload_root(
    environment: Mapping[str, str],
    explicit: str | os.PathLike[str] | None,
    *,
    manifest_witness: dict[str, str] | None = None,
) -> Path:
    raw = explicit
    if raw is None:
        raw = next(
            (environment[key] for key in _PAYLOAD_ROOT_KEYS if environment.get(key)),
            None,
        )
    if raw is None:
        raw = Path(__file__).resolve().parents[1]
    root = Path(raw).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise RegistryRootError(
            "the owning agent-worktrees payload root is unavailable"
        )
    try:
        content = (root / "plugin.json").read_bytes()
        manifest = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        raise RegistryRootError(
            "the owning agent-worktrees payload manifest is invalid"
        ) from error
    if not isinstance(manifest, dict) or manifest.get("name") != _PLUGIN_ID:
        raise RegistryRootError(
            "the selected payload is not agent-worktrees"
        )
    root = root.resolve()
    if manifest_witness is not None and len(content) <= 1024 * 1024:
        manifest_witness[str(root / "plugin.json")] = hashlib.sha256(content).hexdigest()
    return root


def _load_context_helper(payload_root: Path) -> ModuleType:
    """Reuse compilation of exact source bytes, never validator module state."""
    helper = (
        Path(__file__).resolve().parent
        / "installation-context"
        / "installation_context.py"
    )
    if not helper.is_file():
        raise RegistryRootError(
            "the owning payload has no installation-context validator"
        )
    module_name = "_agent_worktrees_registry_installation_context"
    previous = sys.modules.get(module_name)
    root_source = helper.read_bytes()
    compiled: dict[str, tuple[str | bytes, str, CodeType]] = (
        getattr(previous, "_registry_compiled_sources", {})
        if previous is not None
        and getattr(previous, "__file__", None) == str(helper)
        and getattr(previous, "_registry_root_source", None) == root_source
        else {}
    )

    def compile_source(source: str | bytes, filename: str, mode: str) -> CodeType:
        cached = compiled.get(filename)
        if cached is None or cached[:2] != (source, mode):
            cached = (source, mode, compile(source, filename, mode))
            compiled[filename] = cached
        return cached[2]

    spec = importlib.util.spec_from_file_location(module_name, helper)
    if spec is None or spec.loader is None:
        raise RegistryRootError(
            "the installation-context validator cannot be loaded"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    module.__dict__["compile"] = compile_source
    try:
        exec(compile_source(root_source, str(helper), "exec"), module.__dict__)
    except Exception as error:
        sys.modules.pop(module_name, None)
        raise RegistryRootError(
            "the installation-context validator cannot be loaded"
        ) from error
    finally:
        module.__dict__.pop("compile", None)
    module.__dict__["_registry_root_source"] = root_source
    module.__dict__["_registry_compiled_sources"] = compiled
    return module


def resolve_registry_root(
    *,
    legacy_root: str | os.PathLike[str] | None = None,
    payload_root: str | os.PathLike[str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> Path:
    """Return the legacy root or the explicitly validated cell plugin root."""
    environment = environment if environment is not None else os.environ
    context = environment.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if not context:
        return Path(legacy_root) if legacy_root is not None else (
            _legacy_home(environment) / ".agent-worktrees"
        )  # marketplace-isolation: allow legacy-default registry root

    return Path(
        resolve_registry_context(
            payload_root=payload_root,
            environment=environment,
        )["pluginRoot"]
    )


def resolve_registry_context(
    *,
    payload_root: str | os.PathLike[str] | None = None,
    environment: Mapping[str, str] | None = None,
    capture_membership: bool = False,
) -> dict[str, Any]:
    """Return the validated explicit agent-worktrees installation context."""
    environment = environment if environment is not None else os.environ
    context = environment.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if not context:
        raise RegistryRootError("no explicit installation context is selected")

    pointer = Path(context).expanduser()
    if not pointer.is_absolute():
        raise RegistryRootError(
            "COPILOT_EXTENSIONS_CONTEXT must be an absolute path"
        )
    try:
        durable_home = pointer.parents[4]
    except IndexError as error:
        raise RegistryRootError(
            "COPILOT_EXTENSIONS_CONTEXT is outside the installation-cell layout"
        ) from error

    manifest_witness: dict[str, str] = {}
    owner = (
        _payload_root(environment, payload_root, manifest_witness=manifest_witness)
        if capture_membership else _payload_root(environment, payload_root)
    )
    helper = _load_context_helper(owner)
    roots: dict[str, dict[str, str]] = {}
    declared: dict[str, list[object]] = {
        name: [] for name in ("root", "pluginRoot", "namespaceReceipt")
    }
    original_string = getattr(helper, "_string_property", None)
    if capture_membership and callable(original_string):
        def capture_string(value: object, name: str, default: str = "") -> object:
            result = original_string(value, name, default)
            if name in declared:
                declared[name].append(result)
            return result

        helper.__dict__["_string_property"] = capture_string
    original_root = getattr(helper, "_resolve_relative_root", None)
    if capture_membership and callable(original_root):
        def capture_root(plugin_root: Path, relative: str, name: str) -> object:
            resolved_root = original_root(plugin_root, relative, name)
            roots[name] = {
                "path": str(plugin_root / relative),
                "resolved": str(resolved_root),
            }
            return resolved_root

        helper.__dict__["_resolve_relative_root"] = capture_root
    try:
        def resolve() -> dict[str, Any]:
            value: dict[str, Any] = helper.resolve_context(
                context=pointer,
                plugin_id=_PLUGIN_ID,
                payload_root=owner,
                durable_home=durable_home,
                environment=environment,
            )
            source = value.get("source")
            declared_paths: dict[str, str] = {}
            for name, target in (
                ("root", "payloadRoot"), ("pluginRoot", "pluginRoot"),
                ("namespaceReceipt", "namespaceReceipt"),
            ):
                captured = declared[name]
                if (
                    len(captured) == 1 and isinstance(captured[0], str)
                    and os.path.normcase(captured[0]) == os.path.normcase(value[target])
                ):
                    declared_paths[target] = captured[0]
            if capture_membership and isinstance(source, dict) and source.get("kind") in {
                "github", "git", "opaque",
            }:
                cache = getattr(helper, "_VALIDATED_FILE_SHA256", None)
                getter = getattr(cache, "get", None)
                files = getter() if callable(getter) else None
                if isinstance(files, dict):
                    paths = [
                        value["namespaceReceipt"], value["installReceipt"],
                    ]
                    witnesses = dict(manifest_witness)
                    for path in paths:
                        key = os.path.normcase(os.path.abspath(path))
                        witness = files.get(key)
                        metadata = getattr(witness, "metadata", None)
                        digest = getattr(witness, "digest", None)
                        if (
                            not isinstance(metadata, (tuple, list)) or len(metadata) < 2
                            or type(metadata[1]) is not int or not 0 <= metadata[1] <= 1024 * 1024
                            or not isinstance(digest, str) or len(digest) != 64
                            or any(char not in "0123456789abcdef" for char in digest)
                        ):
                            break
                        witnesses[path] = digest
                    if len(witnesses) == 3 and len(declared_paths) == 3 and set(roots) == {
                        "versions", "snapshots", "state", "run", "logs", "cache", "launchers",
                    }:
                        value = {
                            **value, "membershipFiles": witnesses, "membershipRoots": roots,
                            "membershipSourceKind": source["kind"],
                            "membershipDeclaredPaths": declared_paths,
                        }
            return value

        scope = getattr(helper, "_validation_scope", None)
        # Borrow digests of the bytes the original resolver actually validated.
        resolved: dict[str, Any] = (
            scope(resolve)() if capture_membership and callable(scope) else resolve()
        )
        root = Path(resolved["pluginRoot"])
    except Exception as error:
        raise RegistryRootError(str(error)) from error
    finally:
        if capture_membership and callable(original_string):
            helper.__dict__["_string_property"] = original_string
        if capture_membership and callable(original_root):
            helper.__dict__["_resolve_relative_root"] = original_root
    if not root.is_absolute():
        raise RegistryRootError(
            "installation-context validation returned a relative plugin root"
        )
    return resolved


if __name__ == "__main__":
    try:
        print(resolve_registry_root())
    except RegistryRootError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2) from error
