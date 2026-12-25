"""Secret-free, versioned inspection of one running Vault receiver."""

from __future__ import annotations

import re
from typing import Any

CONTRACT = "agent-vault.cache-observation"
VERSION = 1
MAX_TARGETS = 128

ENUMS = {
    "state": {"inspected", "disabled", "missing", "unavailable", "busy", "changed"},
    "recovery": {"inactive", "selected", "unavailable"},
    "coordination": {"not-required", "complete", "pending", "unavailable"},
    "primary": {"readable", "missing", "invalid", "unsupported", "unavailable"},
    "protection": {"user-dpapi", "fernet", "unknown"},
    "key": {"present", "missing", "unavailable"},
    "envelope": {"dpapi", "raw-wrapper", "bare", "unknown", "not-required"},
    "replica": {"absent", "readable", "unavailable", "not-applicable"},
    "revocations": {"readable", "missing", "invalid", "unavailable"},
    "record": {"valid", "missing", "invalid", "unknown"},
}
PREDICATES = (
    "pending_rotation", "binding_matches", "revocation_matches", "fresh", "blocked",
)


def describe(receiver: str) -> dict[str, Any]:
    """Advertise observation independently of package and maintenance versions."""
    return {
        "contract": CONTRACT, "version": VERSION, "owner": "selected-service",
        "returns_credentials": False, "protected_state_effects": "none",
        "receiver": receiver, "max_targets": MAX_TARGETS,
    }


def receiver_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def supported(response: object) -> str | None:
    """Return only the actual compatible running receiver's opaque identity."""
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    metadata = response.get("cache_observation")
    if (
        response.get("accepting_work") is not True or not isinstance(metadata, dict)
        or not receiver_id(metadata.get("receiver"))
        or type(metadata.get("version")) is not int
        or type(metadata.get("max_targets")) is not int
        or metadata != describe(metadata["receiver"])
    ):
        return None
    return str(metadata["receiver"])


def empty_snapshot(count: int, state: str = "unavailable") -> dict[str, Any]:
    return {
        "state": state, "complete": False,
        "selection": {"identity": None, "recovery": "unavailable", "coordination": "unavailable"},
        "primary": {"state": "unavailable", "protection": "unknown"},
        "key": {"state": "unavailable", "envelope": "unknown", "rewrap_on_write": None},
        "replica": {"state": "unavailable", "matches_primary": None},
        "revocations": {
            "state": "unavailable", "bytes": None, "limit": 1048576, "fence_count": None,
        },
        "targets": [{
            "index": index, "state": "unknown", **dict.fromkeys(PREDICATES),
            "generation": None, "relevant_fences": None,
        } for index in range(count)],
    }


def valid_snapshot(snapshot: object, count: int) -> bool:
    """Reject arbitrary receiver data before it can reach CLI output."""
    template = empty_snapshot(count)
    if not isinstance(snapshot, dict) or set(snapshot) != set(template):
        return False
    if not _enum(snapshot["state"], "state") or type(snapshot["complete"]) is not bool:
        return False
    for section in ("selection", "primary", "key", "replica", "revocations"):
        value = snapshot[section]
        if not isinstance(value, dict) or set(value) != set(template[section]):
            return False
    selection = snapshot["selection"]
    identity = selection["identity"]
    if identity is not None and (
        not isinstance(identity, str) or re.fullmatch(r"[a-f0-9]{64}", identity) is None
    ):
        return False
    if (
        not _enum(selection["recovery"], "recovery")
        or not _enum(selection["coordination"], "coordination")
        or not _enum(snapshot["primary"]["state"], "primary")
        or not _enum(snapshot["primary"]["protection"], "protection")
        or not _enum(snapshot["key"]["state"], "key")
        or not _enum(snapshot["key"]["envelope"], "envelope")
        or not _predicate(snapshot["key"]["rewrap_on_write"])
        or not _enum(snapshot["replica"]["state"], "replica")
        or not _predicate(snapshot["replica"]["matches_primary"])
        or not _enum(snapshot["revocations"]["state"], "revocations")
        or snapshot["revocations"]["limit"] != 1048576
        or type(snapshot["revocations"]["limit"]) is not int
    ):
        return False
    if any(not _number(snapshot["revocations"][key]) for key in ("bytes", "fence_count")):
        return False
    targets = snapshot["targets"]
    if not isinstance(targets, list) or len(targets) != count:
        return False
    for index, target in enumerate(targets):
        if (
            not isinstance(target, dict) or set(target) != set(empty_snapshot(1)["targets"][0])
            or type(target["index"]) is not int or target["index"] != index
            or not _enum(target["state"], "record")
            or any(not _predicate(target[key]) for key in PREDICATES)
            or not _number(target["generation"])
        ):
            return False
        fences = target["relevant_fences"]
        if fences is not None and (
            not isinstance(fences, list) or len(fences) != 4
            or any(type(value) is not bool for value in fences)
        ):
            return False
    return not snapshot["complete"] or (
        snapshot["state"] == "inspected"
        and selection["identity"] is not None
        and selection["recovery"] != "unavailable"
        and selection["coordination"] in {"not-required", "complete"}
        and snapshot["primary"]["state"] == "readable"
        and snapshot["key"]["state"] != "unavailable"
        and snapshot["key"]["envelope"] != "unknown"
        and snapshot["revocations"]["state"] in {"readable", "missing"}
        and snapshot["replica"]["state"] in {"absent", "readable"}
        and all(target["state"] != "unknown" for target in targets)
    )


def _predicate(value: object) -> bool:
    return value is None or type(value) is bool


def _enum(value: object, name: str) -> bool:
    return isinstance(value, str) and value in ENUMS[name]


def _number(value: object) -> bool:
    return value is None or type(value) is int and 0 <= value < 2**64
