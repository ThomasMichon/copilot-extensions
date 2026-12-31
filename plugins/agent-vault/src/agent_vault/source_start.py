"""Prepared-application startup through Vault's existing generation owner."""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import sys

from agent_procutil._daemon_instance_identity import runtime_slot_paths
from agent_procutil._short_runtime_slot import is_short_runtime_name

from . import config, configuration


def _path_name(path: Path) -> Path:
    if os.name == "nt":
        name = str(path)
        if name.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + name[8:])
        if name.startswith("\\\\?\\"):
            return Path(name[4:])
    return path


def require_selected_slot() -> None:
    prefix = Path(sys.prefix)
    facts = runtime_slot_paths(prefix)
    if facts is None or prefix.name != ".venv":
        raise ValueError("startup requires its physical installed application")
    generation, slot_path, root_path = facts
    slot, root = Path(slot_path), Path(root_path)
    if (
        _path_name(prefix.resolve(strict=True)) != _path_name(prefix)
        or not Path(__file__).resolve().is_relative_to(prefix.resolve())
        or not root.samefile(config.home_dir())
        or (root / "current-version").read_text(encoding="utf-8-sig").strip() != generation
    ):
        raise ValueError("startup selection differs from the physical application")
    helper = slot / ".runtime-bootstrap" / "versioned_runtime.py"
    if _path_name(helper.resolve(strict=True)) != _path_name(helper):
        raise ValueError("application completion helper is redirected")
    spec = importlib.util.spec_from_file_location("_vault_source_completion", helper)
    if spec is None or spec.loader is None:
        raise ValueError("application completion helper is unavailable")
    runtime = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = runtime
    spec.loader.exec_module(runtime)
    if is_short_runtime_name(slot.name):
        complete = getattr(runtime, "_complete_at", None)
        target = slot
    else:
        complete = getattr(runtime, "is_complete", None)
        target = root
    if not callable(complete) or not complete(target, generation):
        raise ValueError("application startup requires canonical complete construction")


def command(args: argparse.Namespace) -> int:
    try:
        require_selected_slot()
        if args.no_service:
            return 0
        from .service_generation import ensure_selected

        try:
            enabled = configuration.runtime_activation()
        except configuration.ActivationUnresolved as error:
            print(
                f"Error: Agent Vault configuration could not be resolved: {error}",
                file=sys.stderr,
            )
            return 3
        if not enabled:
            # The documented contract: the runtime stays inactive until
            # configuration opts in, so activation succeeds and starts nothing.
            print("Agent Vault stays inactive: configuration does not opt in (enabled=false).")
            return 0
        if not ensure_selected(timeout=300.0):
            print("Error: selected Vault generation is not ready for credential work.", file=sys.stderr)
            return 1
        require_selected_slot()
        return 0
    except (OSError, ValueError, RuntimeError, SyntaxError) as error:
        print(
            f"Error: selected Vault application startup failed ({type(error).__name__}).",
            file=sys.stderr,
        )
        return 1
