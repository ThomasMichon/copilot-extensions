"""Enrollment policy over an injected transactional public-state owner."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock
from typing import Any, Protocol

from .protocol import (
    MAX_AUDIT,
    MAX_PEERS,
    Refused,
    UnknownEffect,
    checked_request,
    encode,
    fields,
    key_fingerprint,
    public_key,
    request,
    roster,
    text,
)


@dataclass(frozen=True)
class Principal:
    """Construct only from an existing authenticator, never from remote JSON."""

    role: str
    fingerprint: str
    machine: str = ""


class StateOwner(Protocol):
    def snapshot(self) -> dict[str, Any]: ...

    def transaction(self, transition: Callable[[dict[str, Any]], Any]) -> Any: ...


def initial_state(peers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"schema": 1, "peers": roster(peers or []), "pending": [], "audit": []}


def validate_state(value: Any) -> dict[str, Any]:
    checked = fields(value, ("schema", "peers", "pending", "audit"))
    encode(checked)
    if type(checked["schema"]) is not int or checked["schema"] != 1:
        raise Refused("invalid-state-schema")
    peers = roster(checked["peers"])
    if not isinstance(checked["pending"], list) or len(checked["pending"]) > MAX_PEERS:
        raise Refused("invalid-pending")
    pending = [checked_request(row) for row in checked["pending"]]
    roster(peers + [row["peer"] for row in pending])
    audit = checked["audit"]
    if not isinstance(audit, list) or len(audit) > MAX_AUDIT:
        raise Refused("invalid-audit")
    for event in audit:
        ev = fields(event, ("operation", "request_id", "fingerprint", "caller", "reason"))
        if ev["operation"] not in ("request", "approve", "recovery", "auto-admit"):
            raise Refused("invalid-audit")
        if (
            not isinstance(ev["fingerprint"], str)
            or len(ev["fingerprint"]) != 64
            or any(c not in "0123456789abcdef" for c in ev["fingerprint"])
            or ev["request_id"] != "enroll-" + ev["fingerprint"][:32]
        ):
            raise Refused("invalid-audit")
        text(ev["caller"])
        if ev["reason"]:
            text(ev["reason"], 256)
        elif ev["reason"] != "":
            raise Refused("invalid-audit")
    return deepcopy({"schema": 1, "peers": peers, "pending": pending, "audit": audit})


class MemoryState:
    """Thread-safe reference owner, NOT durable storage for a live gateway."""

    def __init__(
        self,
        state: dict[str, Any] | None = None,
        commit: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    ) -> None:
        self._value = validate_state(state if state is not None else initial_state())
        self._commit = commit
        self._lock = RLock()
        self._unknown = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._value)

    @property
    def uncertain(self) -> bool:
        with self._lock:
            return self._unknown

    def transaction(self, transition: Callable[[dict[str, Any]], Any]) -> Any:
        with self._lock:
            if self._unknown:
                raise UnknownEffect("state-owner-reconciliation-required")
            before = deepcopy(self._value)
            after = deepcopy(before)
            result = transition(after)
            after = validate_state(after)
            if after != before:
                if self._commit is not None:
                    try:
                        if self._commit(deepcopy(before), deepcopy(after)) is not True:
                            raise UnknownEffect("state-owner-did-not-confirm-commit")
                    except Refused:
                        raise
                    except Exception:
                        self._unknown = True
                        raise UnknownEffect("state-owner-effect-unknown") from None
                self._value = after
            return result

    def reconcile(self, read_owner: Callable[[], dict[str, Any]]) -> None:
        """Explicit read-only owner reconciliation, never a mutation retry."""
        with self._lock:
            confirmed = validate_state(read_owner())
            self._value = confirmed
            self._unknown = False


class Enrollment:
    def __init__(
        self,
        state: StateOwner,
        request_public_key: str,
        recovery_public_key: str,
        *,
        declared_members: frozenset[str] | None = None,
    ) -> None:
        self.state = state
        self.declared_members = declared_members
        binder = getattr(state, "bind_authorities", None)
        if callable(binder):
            binder(request_public_key, recovery_public_key)
        self.authorities = {
            "request": key_fingerprint(request_public_key),
            "recovery": key_fingerprint(recovery_public_key),
        }
        if len(set(self.authorities.values())) != 2:
            raise Refused("authority-role-conflict")
        self._authority_keys = {public_key(request_public_key), public_key(recovery_public_key)}
        self._separation(self.state.snapshot())

    def _separation(self, state: dict[str, Any]) -> None:
        rows = state["peers"] + [r["peer"] for r in state["pending"]]
        if self._authority_keys & {r[k] for r in rows for k in ("public_key", "host_key")}:
            raise Refused("authority-peer-key-conflict")

    def call(self, capability: str, payload: Any, principal: Principal) -> dict[str, Any]:
        """The transport owner authenticates principal outside this method."""
        encode(payload)
        if not isinstance(principal, Principal):
            raise Refused("authenticated-principal-required")

        def transition(state: dict[str, Any]) -> dict[str, Any]:
            self._separation(state)
            if capability == "gateway-peer":
                caller = next((p for p in state["peers"] if p["machine"] == principal.machine), None)
                if (
                    principal.role != "peer"
                    or caller is None
                    or principal.fingerprint != key_fingerprint(caller["public_key"])
                ):
                    raise Refused("peer-authentication-refused")
                return self._peer(state, payload, principal)
            role = {"gateway-request": "request", "gateway-recovery": "recovery"}.get(capability)
            if (
                role is None
                or principal.role != role
                or principal.machine
                or principal.fingerprint != self.authorities[role]
            ):
                raise Refused("authority-authentication-refused")
            return self._authority(state, payload, principal, role)

        result: dict[str, Any] = self.state.transaction(transition)
        return result

    def _candidate(self, state: dict[str, Any], value: Any) -> dict[str, Any]:
        row = request(value)
        records = state["peers"] + [r["peer"] for r in state["pending"]]
        prior = next((p for p in records if p["machine"] == row["peer"]["machine"]), None)
        if prior is not None and prior != row["peer"]:
            raise Refused("identity-rotation-refused")
        roster(records if prior is not None else records + [row["peer"]])
        self._separation({"peers": [row["peer"]], "pending": []})
        return row

    @staticmethod
    def _audit(
        state: dict[str, Any],
        operation: str,
        row: dict[str, Any],
        principal: Principal,
        reason: str = "",
    ) -> None:
        state["audit"].append({
            "operation": operation,
            "request_id": row["request_id"],
            "fingerprint": row["fingerprint"],
            "caller": principal.fingerprint,
            "reason": reason,
        })
        state["audit"] = state["audit"][-MAX_AUDIT:]

    @staticmethod
    def _result(row: dict[str, Any], status: str) -> dict[str, Any]:
        return {"schema": 1, "status": status, **deepcopy(row)}

    def _authority(
        self,
        state: dict[str, Any],
        payload: Any,
        principal: Principal,
        role: str,
    ) -> dict[str, Any]:
        if role == "request":
            checked = fields(payload, ("peer",))
        else:
            checked = fields(payload, ("peer", "fingerprint", "reason", "confirm"))
            if checked["confirm"] is not True:
                raise Refused("recovery-confirmation-required")
            text(checked["reason"], 256)
        row = self._candidate(state, checked["peer"])
        if role == "recovery" and checked["fingerprint"] != row["fingerprint"]:
            raise Refused("recovery-fingerprint-mismatch")
        if row["peer"] in state["peers"]:
            return self._result(row, "active")
        if role == "request":
            if self.declared_members is not None:
                if row["peer"]["machine"] not in self.declared_members:
                    raise Refused("machine-not-declared-in-registry")
                state["pending"] = [p for p in state["pending"] if p != row]
                state["peers"] = roster(state["peers"] + [row["peer"]])
                self._audit(state, "auto-admit", row, principal, "declared-in-machines-registry")
                return self._result(row, "active")
            if row not in state["pending"]:
                if len(state["pending"]) >= MAX_PEERS:
                    raise Refused("pending-capacity")
                state["pending"].append(row)
                self._audit(state, role, row, principal)
            return self._result(row, "pending")
        state["pending"] = [p for p in state["pending"] if p != row]
        state["peers"] = roster(state["peers"] + [row["peer"]])
        self._audit(state, role, row, principal, checked["reason"])
        return self._result(row, "active")

    def _peer(
        self,
        state: dict[str, Any],
        payload: Any,
        principal: Principal,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise Refused("invalid-peer-operation")
        operation = payload.get("operation")
        if operation in ("directory", "pending"):
            fields(payload, ("operation",))
            if operation == "directory":
                return {"peers": deepcopy(state["peers"])}
            return {"schema": 1, "pending": deepcopy(state["pending"])}
        checked = fields(payload, ("operation", "request_id", "fingerprint"))
        if operation != "approve":
            raise Refused("invalid-peer-operation")
        row = next((p for p in state["pending"] if p["request_id"] == checked["request_id"]), None)
        if row is None or row["fingerprint"] != checked["fingerprint"]:
            raise Refused("stale-approval")
        self._candidate(state, row["peer"])
        state["pending"].remove(row)
        state["peers"] = roster(state["peers"] + [row["peer"]])
        self._audit(state, operation, row, principal)
        return self._result(row, "active")
