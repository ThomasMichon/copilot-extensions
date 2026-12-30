"""Intercept only an explicitly requested selected-service preparation."""

from __future__ import annotations

import sys
from pathlib import Path

from zdd.native_passive import SelectedService, preparation_pending, serve_requested_preparation
from zdd.native_passive_runtime import emit_contract
from zdd.native_passive_unit import REFUSED_EXIT, NativePreparationError

from . import __version__
from .boot_enrollment import _selected_launcher
from .install_paths import effective_config_dir, install_dir, systemd_unit_name


def run_if_pending() -> bool:
    root = install_dir()
    try:
        if not preparation_pending(root):
            return False
        selected, _launcher = _selected_launcher(Path.home().resolve())
        if root.resolve(strict=True) != selected or effective_config_dir().resolve(strict=True) != selected:
            raise NativePreparationError("native preparation does not match the selected Bridge root")
        serve_requested_preparation(
            SelectedService(selected, selected, systemd_unit_name(selected), __version__),
        )
        return True
    except (OSError, ValueError, NativePreparationError):
        print("agent-bridge: native passive preparation refused; ordinary startup withheld", file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None


if __name__ == "__main__":
    emit_contract("agent-bridge", __version__)
