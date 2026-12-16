"""Provider-first native receipt reader; no native launch authority is enabled."""

from __future__ import annotations

import json
import re
from typing import Any

CONTRACT = "native-preference-v1"
MAX_BYTES = 4096
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_START = re.compile(r"[0-9]{1,32}\Z")
_FIELDS = frozenset({"model", "reasoning_effort", "context"})
_AUTHORITY = frozenset({"kind", "platform", "mode", "digest", "target", "start", "space"})
_TOP = frozenset({
    "version", "child_pid", "status", "reason", "values", "sources",
    "provider_selected", "authority",
})


def _hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _authority(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != _AUTHORITY:
        return False
    if (
        value["kind"] != CONTRACT or value["platform"] not in ("windows", "linux")
        or value["mode"] not in ("defaults", "selection")
        or not all(_hash(value[key]) for key in ("digest", "target"))
        or not isinstance(value["start"], str) or not _START.fullmatch(value["start"])
    ):
        return False
    space = value["space"]
    hashes = {"home", "settings", "cwd"}
    identity = {"user"} if value["platform"] == "windows" else {"uid", "namespace"}
    if not isinstance(space, dict) or set(space) != hashes | identity:
        return False
    if value["platform"] == "linux":
        if type(space["uid"]) is not int or not 0 <= space["uid"] <= 2**32 - 1:
            return False
        hashes.add("namespace")
    else:
        hashes.add("user")
    return all(_hash(space[key]) for key in hashes)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate native receipt field")
        result[key] = value
    return result


def read_native_receipt(
    payload: bytes, *, child_pid: int, expected_authority: dict[str, Any],
) -> dict[str, Any] | None:
    """Compare bounded wire data with evidence supplied by the owning launch.

    The caller must obtain expected_authority from its retained native launch
    and held child, never from this payload. Parsing alone is not attestation.
    Existing HELLO readers deliberately do not call this until adapters exist.
    """
    if (
        not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_BYTES
        or type(child_pid) is not int or child_pid <= 0
        or not _authority(expected_authority)
    ):
        return None
    try:
        receipt = json.loads(payload, object_pairs_hook=_object)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(receipt, dict) or set(receipt) - _TOP:
        return None
    if (
        type(receipt.get("version")) is not int or receipt["version"] != 3
        or type(receipt.get("child_pid")) is not int or receipt["child_pid"] != child_pid
        or receipt.get("status") not in ("resolved", "missing", "error")
        or not _authority(receipt.get("authority"))
        or receipt["authority"] != expected_authority
        or type(receipt.get("provider_selected", False)) is not bool
    ):
        return None
    reason = receipt.get("reason")
    if "reason" in receipt and (
        not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,127}", reason)
    ):
        return None
    values, sources = receipt.get("values"), receipt.get("sources")
    if (
        not isinstance(values, dict) or not isinstance(sources, dict)
        or set(values) - _FIELDS or set(values) != set(sources)
        or any(not isinstance(v, str) or not v.strip() for v in values.values())
        or any(v not in ("target-settings", "launch-profile") for v in sources.values())
    ):
        return None
    if expected_authority["mode"] == "defaults":
        explicit = receipt.get("provider_selected") is True or sources.get("model") == "launch-profile"
        if not explicit and (
            receipt["status"] != "resolved"
            or not values.get("model") or not values.get("reasoning_effort")
        ):
            return None
    return receipt
