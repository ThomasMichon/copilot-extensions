"""Intercept selected-coordinator preparation before opening the task queue."""

from __future__ import annotations

import sys
from pathlib import Path

from zdd.native_passive import SelectedService, preparation_pending, serve_requested_preparation
from zdd.native_passive_runtime import emit_contract
from zdd.native_passive_unit import REFUSED_EXIT

from . import __version__, config
from .install_paths import install_dir, native_systemd_suffix
from .source_start import require_selected_preparation


def _selected_target() -> tuple[Path, str]:
    root = install_dir()
    selected = require_selected_preparation()
    if root.resolve(strict=True) != selected:
        raise ValueError("native preparation does not match the selected coordinator")
    suffix = native_systemd_suffix(root)
    name = f"agent-dispatch-{suffix}.service" if suffix else "agent-dispatch.service"
    return selected, name


def run_if_pending() -> bool:
    root = install_dir()
    try:
        if not preparation_pending(root):
            return False
        selected, name = _selected_target()
        serve_requested_preparation(SelectedService(
            selected, config.routing_dir().resolve(strict=True), name, __version__,
        ))
        return True
    except (OSError, ValueError, RuntimeError):
        print("agent-dispatch: native passive preparation refused; queue startup withheld", file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None


if __name__ == "__main__":
    emit_contract("agent-dispatch", __version__, _selected_target)
