"""Verify that the exact selected interpreter can receive passive preparation."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .native_passive_unit import NativePreparationError, linux_uid

_SCHEMA = "zdd.native-passive-preparation"


def _payload(service: str, generation: str, root: Path, unit: str) -> dict[str, object]:
    return {
        "schema": _SCHEMA, "version": 1, "service": service, "generation": generation,
        "root": str(root), "unit": unit,
    }


def emit_contract(
    service: str, generation: str, select: Callable[[], tuple[Path, str]],
) -> None:
    """Single read-only probe; a runtime with no preparation module cannot reply."""
    if sys.argv[1:] != ["--contract"] or sys.platform != "linux":
        raise SystemExit(2)
    try:
        root, unit = select()
    except (OSError, ValueError, RuntimeError):
        raise SystemExit(2) from None
    print(json.dumps(_payload(service, generation, root, unit)), flush=True)


def _signature(executable: Path) -> tuple[int, ...]:
    entry = executable.lstat()
    info = executable.stat()
    if (
        not executable.is_absolute() or executable.parent.resolve(strict=True) != executable.parent
        or entry.st_uid not in (0, linux_uid())
        or not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, linux_uid())
        or info.st_mode & 0o022 or not os.access(executable, os.X_OK)
    ):
        raise NativePreparationError("selected preparation interpreter identity is unavailable")
    return (
        entry.st_dev, entry.st_ino, entry.st_mtime_ns, entry.st_size,
        info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size,
    )


@dataclass(frozen=True)
class RuntimeSupport:
    executable: Path
    identity: tuple[int, ...]

    def verify_unchanged(self, executable: Path) -> None:
        if executable != self.executable or _signature(executable) != self.identity:
            raise NativePreparationError("selected preparation interpreter changed")


def probe_runtime(
    executable: Path, unit: str, generation: str, root: Path, timeout: float,
) -> RuntimeSupport:
    """Require the selected runtime's exact standalone preparation capability."""
    if not isinstance(executable, Path):
        raise NativePreparationError("selected definition did not identify its interpreter")
    if unit == "agent-bridge.service" or unit.startswith("agent-bridge-"):
        service, module = "agent-bridge", "agent_bridge"
    elif unit == "agent-dispatch.service" or unit.startswith("agent-dispatch-"):
        service, module = "agent-dispatch", "agent_dispatch"
    else:
        raise NativePreparationError("selected preparation runtime has no probe contract")
    try:
        witness = RuntimeSupport(executable, _signature(executable))
        result = subprocess.run(
            [str(executable), "-I", "-B", "-m", f"{module}.native_passive_start", "--contract"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=min(timeout, 3), check=False,
        )
        if result.returncode or len(result.stdout) > 1024:
            raise ValueError
        payload = json.loads(result.stdout)
        if (
            not isinstance(payload, dict) or type(payload.get("version")) is not int
            or payload != _payload(service, generation, root, unit)
        ):
            raise ValueError
        witness.verify_unchanged(executable)
        return witness
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise NativePreparationError("selected runtime does not confirm native preparation support") from None
