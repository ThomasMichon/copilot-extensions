"""Shared types and strict JSON loader for disk-backed replay storage."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

Document = dict[str, Any]


@dataclass(frozen=True)
class ReplayServiceIdentity:
    """Trusted storage binding, not authentication or placement authority."""

    fleet: str
    gateway: str
    slot: str

    def __post_init__(self) -> None:
        for value in (self.fleet, self.gateway, self.slot):
            if (
                not isinstance(value, str) or not value or len(value) > 256
                or any(ord(char) < 32 for char in value)
            ):
                raise ValueError("invalid replay service identity")

    def document(self) -> dict[str, str]:
        return {"fleet": self.fleet, "gateway": self.gateway, "slot": self.slot}


class ReplayStoreInvalid(ValueError):
    """Previously provisioned replay state cannot be restored."""


class ReplayCallerExpired(PermissionError):
    """Caller authority expired before a transaction could commit."""


def json_object(raw: bytes) -> Document:
    def pairs(items: list[tuple[str, object]]) -> Document:
        result: Document = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON member")
            result[key] = value
        return result

    def invalid_constant(_value: str) -> None:
        raise ValueError("non-finite JSON number")

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value
