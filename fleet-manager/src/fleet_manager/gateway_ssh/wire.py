"""Explicit source-wire compatibility; never substitute a shared digest on SSH."""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

from . import protocol as shared


class SharedWire:
    """Default shared wire format using ``protocol`` peer records directly."""

    @staticmethod
    def request(value: Any) -> dict[str, Any]:
        return shared.request(value)

    @staticmethod
    def checked_request(value: Any) -> dict[str, Any]:
        return shared.checked_request(value)

    @staticmethod
    def response(value: Any, expected: Any = None) -> dict[str, Any]:
        return shared.response(value, expected)


class PrototypeWire:
    """v1 wire peers carry ``user`` instead of ``relay_port``; fingerprints stay v1.

    The SDK presents shared public peer descriptors. Login and relay bindings
    are explicitly selected configuration, never guessed or canonicalized.
    """

    def __init__(self, machines: Mapping[str, Mapping[str, Any]]) -> None:
        self.machines = machines

    def to_wire(self, value: Any) -> dict[str, Any]:
        record = shared.peer(value)
        declaration = self.machines.get(record["machine"])
        if declaration is None or declaration["relay_port"] != record["relay_port"]:
            raise shared.Refused("undeclared-prototype-peer")
        return {k: record[k] for k in ("machine", "public_key", "host_key")} | {
            "user": declaration["user"]
        }

    def from_wire(self, value: Any) -> dict[str, Any]:
        checked = shared.fields(value, ("machine", "user", "public_key", "host_key"))
        declaration = self.machines.get(checked["machine"])
        if declaration is None or checked["user"] != declaration["user"]:
            raise shared.Refused("prototype-login-binding-mismatch")
        return shared.peer(
            {k: checked[k] for k in ("machine", "public_key", "host_key")}
            | {"relay_port": declaration["relay_port"]}
        )

    def request(self, value: Any) -> dict[str, Any]:
        digest = hashlib.sha256(shared.encode(self.to_wire(value))).hexdigest()
        return {
            "request_id": "enroll-" + digest[:32],
            "fingerprint": digest,
            "peer": shared.peer(value),
        }

    def checked_request(self, value: Any) -> dict[str, Any]:
        checked = shared.fields(value, ("request_id", "fingerprint", "peer"))
        if checked != self.request(checked["peer"]):
            raise shared.Refused("prototype-request-identity-mismatch")
        return dict(checked)

    def response(self, value: Any, expected: Any = None) -> dict[str, Any]:
        checked = shared.fields(value, ("schema", "status", "request_id", "fingerprint", "peer"))
        if (
            type(checked["schema"]) is not int
            or checked["schema"] != 1
            or checked["status"] not in ("pending", "active")
        ):
            raise shared.Refused("invalid-prototype-response")
        self.checked_request({k: checked[k] for k in ("request_id", "fingerprint", "peer")})
        if expected is not None and checked["peer"] != shared.peer(expected):
            raise shared.Refused("prototype-response-peer-mismatch")
        return dict(checked)

    def payload(self, value: Mapping[str, Any]) -> dict[str, Any]:
        if "peer" in value:
            return {**value, "peer": self.to_wire(value["peer"])}
        return dict(value)

    def reply(self, capability: str, payload: Mapping[str, Any], value: Any) -> dict[str, Any]:
        shared.encode(value)
        if capability in ("gateway-request", "gateway-recovery") or payload.get("operation") == "approve":
            checked = shared.fields(value, ("schema", "status", "request_id", "fingerprint", "peer"))
            result = {**checked, "peer": self.from_wire(checked["peer"])}
            return self.response(result)
        if payload.get("operation") == "directory":
            checked = shared.fields(value, ("peers",))
            if not isinstance(checked["peers"], list) or len(checked["peers"]) > shared.MAX_PEERS:
                raise shared.Refused("invalid-prototype-directory")
            return {"peers": shared.roster([self.from_wire(r) for r in checked["peers"]])}
        checked = shared.fields(value, ("schema", "pending"))
        if (
            type(checked["schema"]) is not int
            or checked["schema"] != 1
            or not isinstance(checked["pending"], list)
            or len(checked["pending"]) > shared.MAX_PEERS
        ):
            raise shared.Refused("invalid-prototype-pending")
        rows: list[dict[str, Any]] = []
        for row in checked["pending"]:
            row_checked = shared.fields(row, ("request_id", "fingerprint", "peer"))
            rows.append(self.checked_request({**row_checked, "peer": self.from_wire(row_checked["peer"])}))
        shared.roster([r["peer"] for r in rows])
        return {"schema": 1, "pending": rows}
