"""Gateway SSH driver sub-module of ``fleet-manager``."""

from __future__ import annotations

from pathlib import Path

from .driver import (
    Credential,
    EffectsOwner,
    FleetDriver,
    LifecycleOwner,
    MemoryEffects,
    ProfileOwner,
    RegisteredTransport,
)
from .enrollment import Enrollment, MemoryState, Principal, initial_state, validate_state
from .files import FileEffects, FileState
from .protocol import (
    CAPABILITIES,
    Refused,
    UnknownEffect,
    checked_request,
    decode,
    directory,
    encode,
    key_fingerprint,
    machine,
    peer,
    public_key,
    request,
    response,
    roster,
)
from .topology import COMPAT_LABELS, LABEL
from .wire import PrototypeWire, SharedWire

_KNOWN_DRIVER_MODULES = frozenset({"gateway-ssh", "topology"})


def driver_module_path(module: str = "gateway-ssh") -> Path | None:
    """Return the packaged ``module.yaml`` for a ``fleet-manager`` SSH driver module."""
    if module not in _KNOWN_DRIVER_MODULES:
        return None
    candidate = Path(__file__).resolve().parent / "transports" / module / "module.yaml"
    return candidate if candidate.is_file() else None


__all__ = [
    "CAPABILITIES",
    "COMPAT_LABELS",
    "Credential",
    "EffectsOwner",
    "Enrollment",
    "FileEffects",
    "FileState",
    "FleetDriver",
    "LABEL",
    "LifecycleOwner",
    "MemoryEffects",
    "MemoryState",
    "Principal",
    "ProfileOwner",
    "PrototypeWire",
    "Refused",
    "RegisteredTransport",
    "SharedWire",
    "UnknownEffect",
    "checked_request",
    "decode",
    "directory",
    "driver_module_path",
    "encode",
    "initial_state",
    "key_fingerprint",
    "machine",
    "peer",
    "public_key",
    "request",
    "response",
    "roster",
    "validate_state",
]
