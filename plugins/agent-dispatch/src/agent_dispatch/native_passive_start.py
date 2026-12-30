"""Intercept selected-coordinator preparation before opening the task queue."""

from __future__ import annotations

import sys

from zdd.native_passive import SelectedService, preparation_pending, serve_requested_preparation
from zdd.native_passive_runtime import emit_contract
from zdd.native_passive_unit import REFUSED_EXIT
from zdd.native_passive_unit import NativePreparationError

from . import __version__, config
from .install_paths import install_dir, native_systemd_suffix
from .source_start import require_selected_generation


def run_if_pending() -> bool:
    root = install_dir()
    suffix = native_systemd_suffix(root)
    name = f"agent-dispatch-{suffix}.service" if suffix else "agent-dispatch.service"
    try:
        if not preparation_pending(root):
            return False
        selected = require_selected_generation()
        if root.resolve(strict=True) != selected:
            raise NativePreparationError("native preparation does not match the selected coordinator")
        serve_requested_preparation(SelectedService(
            selected, config.routing_dir().resolve(strict=True), name, __version__,
        ))
        return True
    except (OSError, ValueError, RuntimeError):
        print("agent-dispatch: native passive preparation refused; queue startup withheld", file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None


if __name__ == "__main__":
    emit_contract("agent-dispatch", __version__)
