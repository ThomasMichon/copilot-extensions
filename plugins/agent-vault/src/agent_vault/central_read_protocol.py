"""Versioned, single-field central Vault read protocol."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

METHOD = "POST"
PATH = "/vault/v1/cache/read"
VERSION = 1
MAX_OFFLINE_SECONDS = 900
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
_MAX_VALUE_BYTES = 8192


def identifier(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def number(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def timestamp(value: object) -> bool:
    return isinstance(value, (int, float)) and type(value) is not bool and 0 < value <= 2**53 - 1


def valid_value(value: object) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_VALUE_BYTES:
        return False
    try:
        return len(value.encode("utf-8")) <= _MAX_VALUE_BYTES
    except UnicodeEncodeError:
        return False


class Outcome(str, Enum):
    OK = "ok"
    OFFLINE = "offline"
    UNAVAILABLE = "temporarily_unavailable"
    IDENTITY_DENIED = "identity_denied"
    BINDING_DENIED = "binding_denied"
    NO_VALUE = "no_value"
    REFUSED = "refused"
    LOCAL = "not_enrolled"


class TemporarilyUnavailable(RuntimeError):
    """Only for an admitted, explicitly classified pre-response outage."""


@dataclass(frozen=True)
class ReadRequest:
    request_id: str
    binding: str

    def wire(self) -> dict[str, object]:
        return {"version": VERSION, "request_id": self.request_id, "binding": self.binding}

    @classmethod
    def parse(cls, body: object) -> ReadRequest | None:
        if not isinstance(body, dict) or body.keys() != {"version", "request_id", "binding"}:
            return None
        if type(body["version"]) is not int or body["version"] != VERSION:
            return None
        if not identifier(body["request_id"]) or not identifier(body["binding"]):
            return None
        return cls(body["request_id"], body["binding"])


@dataclass(frozen=True)
class Lease:
    installation: str
    generation: int
    policy_epoch: int
    revision: int
    issued_at: float
    identity_expires_at: int
    expires_at: int
    offline_until: int | None

    def wire(self) -> dict[str, object]:
        return vars(self).copy()

    @classmethod
    def parse(cls, body: object) -> Lease | None:
        if not isinstance(body, dict) or body.keys() != cls.__dataclass_fields__.keys():
            return None
        if not identifier(body["installation"]):
            return None
        if not timestamp(body["issued_at"]) or not all(
            number(body[name])
            for name in body.keys() - {"installation", "issued_at", "offline_until"}
        ):
            return None
        expires = min(body["expires_at"], body["identity_expires_at"])
        if not body["issued_at"] < expires:
            return None
        offline = body["offline_until"]
        if offline is not None and (
            not number(offline)
            or not body["issued_at"] < offline <= expires
            or offline - body["issued_at"] > MAX_OFFLINE_SECONDS
        ):
            return None
        return cls(**body)


@dataclass(frozen=True)
class OutageAdmission:
    installation: str
    generation: int
    policy_epoch: int
    identity_expires_at: int
    issued_at: float
    offline_allowed: bool

    def wire(self) -> dict[str, object]:
        return vars(self).copy()

    @classmethod
    def parse(cls, body: object) -> OutageAdmission | None:
        if not isinstance(body, dict) or body.keys() != cls.__dataclass_fields__.keys():
            return None
        if (
            not identifier(body["installation"])
            or body["offline_allowed"] is not True
            or not all(
                number(body[key]) for key in ("generation", "policy_epoch", "identity_expires_at")
            )
            or not timestamp(body["issued_at"])
            or body["issued_at"] >= body["identity_expires_at"]
        ):
            return None
        return cls(**body)


@dataclass(frozen=True)
class Reply:
    request: ReadRequest
    outcome: Outcome
    lease: Lease | None = None
    value: str | None = field(default=None, repr=False)
    admission: OutageAdmission | None = None

    def wire(self) -> dict[str, object]:
        body = {**self.request.wire(), "outcome": self.outcome.value}
        if self.lease is not None:
            body.update(lease=self.lease.wire(), value=self.value)
        if self.admission is not None:
            body["admission"] = self.admission.wire()
        return body

    @classmethod
    def parse(cls, body: object, request: ReadRequest) -> Reply | None:
        if not isinstance(body, dict):
            return None
        header = request.wire()
        if any(body.get(name) != value for name, value in header.items()):
            return None
        if type(body.get("version")) is not int or type(body.get("outcome")) is not str:
            return None
        try:
            outcome = Outcome(body.get("outcome"))
        except ValueError:
            return None
        expected = header.keys() | {"outcome"}
        if outcome is Outcome.OK:
            if body.keys() != expected | {"lease", "value"} or not valid_value(body["value"]):
                return None
            lease = Lease.parse(body["lease"])
            return cls(request, outcome, lease, body["value"]) if lease is not None else None
        if outcome is Outcome.UNAVAILABLE:
            if body.keys() != expected | {"admission"}:
                return None
            admission = OutageAdmission.parse(body["admission"])
            return cls(request, outcome, admission=admission) if admission is not None else None
        if outcome in {Outcome.LOCAL, Outcome.OFFLINE} or body.keys() != expected:
            return None
        return cls(request, outcome)


@dataclass(frozen=True)
class AuditEvent:
    outcome: Outcome
    request: ReadRequest | None
    installation: str | None = None
    policy_epoch: int | None = None


Audit = Callable[[AuditEvent], bool]


def audited(sink: Audit, event: AuditEvent) -> bool:
    try:
        return sink(event) is True
    except Exception:
        return False
