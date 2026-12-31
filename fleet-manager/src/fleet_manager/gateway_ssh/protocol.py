"""Bounded public Gateway SSH protocol; no credentials or machine-local config."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from typing import Any, cast

from ..gateway_ssh_provider import public_key as _raw_provider_public_key
from ..planning import PlanError

_provider_public_key = cast(Callable[[Any], str], _raw_provider_public_key)

MAX_BYTES = 262144
MAX_PEERS = 128
MAX_AUDIT = 128
CAPABILITIES = ("gateway-request", "gateway-peer", "gateway-recovery")


class Refused(ValueError):
    """Validation or an owner-declared, definitely unapplied operation."""


class UnknownEffect(RuntimeError):
    """An owner may have accepted an operation; reconcile before another write."""


def fields(value: Any, expected: Iterable[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(expected):
        raise Refused("unexpected-fields")
    return value


def text(value: Any, limit: int = 128) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or any(ord(c) < 32 or ord(c) > 126 for c in value)
    ):
        raise Refused("invalid-text")
    return value


def machine(value: Any) -> str:
    label = text(value, 63)
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label):
        raise Refused("invalid-machine")
    return label


def encode(value: Any) -> bytes:
    try:
        data = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise Refused("invalid-json") from exc
    if len(data) > MAX_BYTES:
        raise Refused("json-too-large")
    return data


def decode(data: str | bytes) -> Any:
    if not isinstance(data, (str, bytes)) or len(data) > MAX_BYTES:
        raise Refused("json-too-large")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name, value in pairs:
            if name in result:
                raise Refused("duplicate-json-field")
            result[name] = value
        return result

    def constant(_value: str) -> Any:
        raise Refused("invalid-json-constant")

    try:
        value = json.loads(data, object_pairs_hook=unique, parse_constant=constant)
        encode(value)
        return value
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise Refused("invalid-json") from exc


def public_key(value: Any) -> str:
    """Validate canonical single-line ssh-ed25519 key via fleet-manager's provider."""
    try:
        return str(_provider_public_key(value))
    except PlanError as exc:
        raise Refused("invalid-public-key") from exc


def key_fingerprint(value: Any) -> str:
    raw = base64.b64decode(public_key(value).split(" ")[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def peer(value: Any) -> dict[str, Any]:
    checked = fields(value, ("machine", "public_key", "host_key", "relay_port"))
    result = dict(checked)
    machine(result["machine"])
    public_key(result["public_key"])
    public_key(result["host_key"])
    if result["public_key"] == result["host_key"]:
        raise Refused("authentication-host-key-conflict")
    if type(result["relay_port"]) is not int or not 1024 <= result["relay_port"] <= 65535:
        raise Refused("invalid-relay-port")
    return result


def roster(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > MAX_PEERS:
        raise Refused("invalid-roster")
    rows = [peer(row) for row in value]
    for field_name in ("machine", "relay_port", "public_key", "host_key"):
        if len({row[field_name] for row in rows}) != len(rows):
            raise Refused("roster-conflict")
    if {r["public_key"] for r in rows} & {r["host_key"] for r in rows}:
        raise Refused("roster-key-role-conflict")
    return sorted(rows, key=lambda row: str(row["machine"]))


def request(value: Any) -> dict[str, Any]:
    record = peer(value)
    digest = hashlib.sha256(encode(record)).hexdigest()
    return {"request_id": "enroll-" + digest[:32], "fingerprint": digest, "peer": record}


def checked_request(value: Any) -> dict[str, Any]:
    checked = fields(value, ("request_id", "fingerprint", "peer"))
    if checked != request(checked["peer"]):
        raise Refused("request-identity-mismatch")
    return dict(checked)


def response(value: Any, expected: Any = None) -> dict[str, Any]:
    checked = fields(value, ("schema", "status", "request_id", "fingerprint", "peer"))
    if (
        type(checked["schema"]) is not int
        or checked["schema"] != 1
        or checked["status"] not in ("pending", "active")
    ):
        raise Refused("invalid-response")
    record = checked_request({k: checked[k] for k in ("request_id", "fingerprint", "peer")})
    if expected is not None and record["peer"] != peer(expected):
        raise Refused("response-identity-drift")
    return dict(checked)


def directory(value: Any, selected: Any, own: Any) -> dict[str, list[dict[str, Any]]]:
    """Validate the whole directory before filtering to exact selected identities."""
    checked = fields(value, ("peers",))
    rows = roster(checked["peers"])
    wanted = roster(selected)
    if peer(own) not in wanted:
        raise Refused("own-peer-not-selected")
    by_name = {row["machine"]: row for row in rows}
    if any(by_name.get(row["machine"]) != row for row in wanted):
        raise Refused("directory-selected-identity-mismatch")
    return {"peers": wanted}
