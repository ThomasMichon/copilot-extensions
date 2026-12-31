"""Intercept selected-coordinator preparation before opening the task queue."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from zdd.native_passive import RetryReadback, SelectedService, preparation_pending, serve_requested_preparation
from zdd.native_passive_runtime import emit_contract
from zdd.native_passive_unit import REFUSED_EXIT, NativePreparationError

from . import __version__, config
from .install_paths import install_dir, native_systemd_suffix
from .source_start import _require_selected_facts

NATIVE_SERVE_STAGE = ".native-serve"


def run_if_serving_requested(*, conflicting_options: bool) -> bool:
    root = install_dir()
    try:
        (root / NATIVE_SERVE_STAGE).lstat()
    except FileNotFoundError:
        return False
    from .native_serving_launch import run_requested_serving

    return run_requested_serving(root, conflicting_options=conflicting_options)


def require_selected_preparation() -> Path:
    """Prove the selected complete physical slot, including ordinary releases."""
    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    facts = runtime_slot_paths(sys.prefix)
    if facts is None:
        raise ValueError("native preparation requires a physical selected coordinator slot")
    return _require_selected_facts(facts, owner="Coordinator standby")


def _selected_target() -> tuple[Path, str]:
    root = install_dir()
    selected = require_selected_preparation()
    if root.resolve(strict=True) != selected:
        raise ValueError("native preparation does not match the selected coordinator")
    suffix = native_systemd_suffix(root)
    name = f"agent-dispatch-{suffix}.service" if suffix else "agent-dispatch.service"
    return selected, name


def _retained_target(root: Path) -> tuple[Path, str]:
    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    layout = runtime_slot_paths(Path(sys.prefix).resolve())
    if layout is None or layout[0] != __version__ or Path(layout[2]) != root:
        raise NativePreparationError("retained preparation does not match the Dispatch installation")
    suffix = native_systemd_suffix(root)
    return root, f"agent-dispatch-{suffix}.service" if suffix else "agent-dispatch.service"


def run_if_pending(*, retained_only: bool = False) -> bool:
    root = install_dir()
    try:
        if not preparation_pending(root):
            if retained_only:
                raise NativePreparationError("the bound Dispatch preparation is no longer present")
            return False
        selected, name = _retained_target(root.resolve(strict=True))
        result = serve_requested_preparation(SelectedService(
            selected, config.routing_dir().resolve(strict=True), name, __version__,
        ))
        if result is False:
            raise NativePreparationError("the bound Dispatch preparation retired before startup")
        if isinstance(result, RetryReadback):
            print(json.dumps(result.report()), file=sys.stderr)
        return True
    except NativePreparationError as error:
        print(json.dumps(error.report()), file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None
    except (OSError, ValueError, RuntimeError):
        print(json.dumps(NativePreparationError("selected Dispatch preparation unavailable").report()), file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None


if __name__ == "__main__":
    if sys.argv[1:] == ["--retained"]:
        run_if_pending(retained_only=True)
    else:
        emit_contract("agent-dispatch", __version__, _selected_target)
