"""Private stdin credential admission for a zero-agent hub."""

from __future__ import annotations

import json
import os
import stat
from typing import Any, BinaryIO

_MAX_CREDENTIAL_BYTES = 64 * 1024
_CREDENTIAL_FIELDS = frozenset({"caller_tokens", "spoke_token", "spoke_tokens"})


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate credential key")
        result[key] = value
    return result


def read_hub_credentials(stream: BinaryIO) -> dict[str, Any]:
    """Read one bounded, private JSON record. Never include input in errors."""
    try:
        if not stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        line = stream.readline(_MAX_CREDENTIAL_BYTES + 1)
        if len(line) > _MAX_CREDENTIAL_BYTES:
            raise ValueError
        data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RecursionError):
        raise ValueError("Invalid or oversized hub credential record") from None
    if (
        not isinstance(data, dict)
        or data.keys() - _CREDENTIAL_FIELDS
        or not isinstance(data.get("caller_tokens"), dict)
    ):
        raise ValueError("Invalid hub credential record shape")
    return data
