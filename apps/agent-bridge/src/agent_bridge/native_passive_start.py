"""Intercept only an explicitly requested selected-service preparation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from zdd.native_passive import RetryReadback, SelectedService, preparation_pending, serve_requested_preparation
from zdd.native_passive_runtime import emit_contract
from zdd.native_passive_unit import REFUSED_EXIT, NativePreparationError

from . import __version__
from .boot_enrollment import _selected_launcher
from .install_paths import effective_config_dir, install_dir, systemd_unit_name


def _selected_target() -> tuple[Path, str]:
    selected, _launcher = _selected_launcher(Path.home().resolve())
    if install_dir().resolve(strict=True) != selected or effective_config_dir().resolve(strict=True) != selected:
        raise NativePreparationError("native preparation does not match the selected Bridge root")
    return selected, systemd_unit_name(selected)


def _retained_target(root: Path) -> tuple[Path, str]:
    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    layout = runtime_slot_paths(Path(sys.prefix).resolve())
    if (
        layout is None or layout[0] != __version__ or Path(layout[2]) != root
        or effective_config_dir().resolve(strict=True) != root
    ):
        raise NativePreparationError("retained preparation does not match the Bridge installation")
    return root, systemd_unit_name(root)


def run_if_pending(*, retained_only: bool = False) -> bool:
    root = install_dir()
    try:
        if not preparation_pending(root):
            if retained_only:
                raise NativePreparationError("the bound Bridge preparation is no longer present")
            return False
        selected, name = _retained_target(root.resolve(strict=True))
        result = serve_requested_preparation(
            SelectedService(selected, selected, name, __version__),
        )
        if result is False:
            raise NativePreparationError("the bound Bridge preparation retired before startup")
        if isinstance(result, RetryReadback):
            print(json.dumps(result.report()), file=sys.stderr)
        return True
    except NativePreparationError as error:
        print(json.dumps(error.report()), file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None
    except (OSError, ValueError):
        print(json.dumps(NativePreparationError("selected Bridge preparation unavailable").report()), file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None


if __name__ == "__main__":
    if sys.argv[1:] == ["--retained"]:
        run_if_pending(retained_only=True)
    else:
        emit_contract("agent-bridge", __version__, _selected_target)
