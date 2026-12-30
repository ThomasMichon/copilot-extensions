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


def run_if_pending() -> bool:
    root = install_dir()
    try:
        if not preparation_pending(root):
            return False
        selected, name = _selected_target()
        result = serve_requested_preparation(
            SelectedService(selected, selected, name, __version__),
        )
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
    emit_contract("agent-bridge", __version__, _selected_target)
