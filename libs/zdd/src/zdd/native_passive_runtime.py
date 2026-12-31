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

from .native_passive_unit import NativePreparationError, NativeUnit, PreparationReason, linux_uid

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

    def wire(self) -> dict[str, object]:
        return {"executable": str(self.executable), "identity": list(self.identity)}

    @classmethod
    def from_wire(cls, value: object) -> RuntimeSupport:
        if isinstance(value, dict):
            executable, identity = value.get("executable"), value.get("identity")
            if (
                isinstance(executable, str) and Path(executable).is_absolute()
                and isinstance(identity, list) and len(identity) == 8
                and all(type(part) is int for part in identity)
            ):
                return cls(Path(executable), tuple(identity))
        raise NativePreparationError("retained preparation has no exact runtime witness")


def _service_entrypoint(unit: str) -> tuple[str, str, str]:
    if unit == "agent-bridge.service" or unit.startswith("agent-bridge-"):
        return "agent-bridge", "agent_bridge", "start"
    if unit == "agent-dispatch.service" or unit.startswith("agent-dispatch-"):
        return "agent-dispatch", "agent_dispatch", "serve"
    raise NativePreparationError("selected preparation runtime has no probe contract")


def require_pinned_start(unit: NativeUnit, executable: Path, root: Path) -> None:
    """The loaded native command must not resolve current-version on a restart."""
    _, module, verb = _service_entrypoint(unit.name)
    if isinstance(executable, Path) and executable.is_relative_to(root / "versions"):
        slot = executable.parent.parent
        if slot.name == ".venv":
            slot = slot.parent
        if (
            slot.parent == root / "versions" and executable.parent.name == "bin"
            and executable.name in ("python", "python3") and ".." not in executable.parts
            and unit.entrypoint == (str(executable), "-I", "-B", "-m", module, verb)
        ):
            return
    raise NativePreparationError(
        "selected native startup is not generation-pinned",
        next_action="qualify-generation-pinned-native-startup", reason=PreparationReason.NATIVE_STARTUP_UNPINNED,
    )


def probe_runtime(
    executable: Path, unit: str, generation: str, root: Path, timeout: float,
) -> RuntimeSupport:
    """Require the selected runtime's exact standalone preparation capability."""
    if not isinstance(executable, Path):
        raise NativePreparationError("selected definition did not identify its interpreter")
    service, module, _ = _service_entrypoint(unit)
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
