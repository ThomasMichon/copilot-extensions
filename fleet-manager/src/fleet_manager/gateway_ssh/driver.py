"""Fleet-facing composition of existing owners, with no provider fallback."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock
from typing import Any, Protocol

from .protocol import (
    Refused,
    UnknownEffect,
    directory,
    encode,
    fields,
    peer,
    public_key,
    roster,
    text,
)
from .wire import SharedWire


@dataclass(frozen=True)
class Credential:
    """Public identity plus an owner-opaque handle; never private key material."""

    public_key: str
    handle: object

    def __post_init__(self) -> None:
        public_key(self.public_key)
        if self.handle is None or isinstance(self.handle, (bytes, bytearray, memoryview)):
            raise Refused("credential-handle-required")


@dataclass(frozen=True)
class RegisteredTransport:
    """An already selected owner route; not a provisioning API."""

    provider: str
    route: str
    available: Callable[[], bool]
    call: Callable[[str, dict[str, Any], Credential], dict[str, Any]]

    def __post_init__(self) -> None:
        text(self.provider, 64)
        text(self.route)
        if not callable(self.available) or not callable(self.call):
            raise Refused("registered-owner-callables-required")


class ProfileOwner(Protocol):
    def apply(self, directory: dict[str, Any]) -> bool: ...


class LifecycleOwner(Protocol):
    def ready(self) -> bool: ...

    def prove(self, own: dict[str, Any], credential: Credential) -> dict[str, Any]: ...

    def finalize(self, directory: dict[str, Any]) -> bool: ...


class EffectsOwner(Protocol):
    @property
    def blocked(self) -> bool: ...

    def execute(self, operation: str, callback: Callable[[], Any]) -> Any: ...


class WireCodec(Protocol):
    def request(self, value: Any) -> dict[str, Any]: ...

    def checked_request(self, value: Any) -> dict[str, Any]: ...

    def response(self, value: Any, expected: Any = None) -> dict[str, Any]: ...


class MemoryEffects:
    """Serialized reference journal for tests and nonpersistent callers."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._blocked = False

    @property
    def blocked(self) -> bool:
        with self._lock:
            return self._blocked

    def execute(self, operation: str, callback: Callable[[], Any]) -> Any:
        text(operation)
        with self._lock:
            if self._blocked:
                raise UnknownEffect("owner-reconciliation-required")
            try:
                return callback()
            except Refused:
                raise
            except Exception:
                self._blocked = True
                raise UnknownEffect("owner-effect-unknown") from None

    def reconcile(self, read_owner: Callable[[], bool]) -> None:
        with self._lock:
            if read_owner() is not True:
                raise UnknownEffect("owner-reconciliation-incomplete")
            self._blocked = False


class FleetDriver:
    """Callable driver. No installation, enrollment, or recovery in restore/read."""

    def __init__(
        self,
        transport: RegisteredTransport,
        identity: Callable[[str], Credential],
        profiles: ProfileOwner,
        lifecycle: LifecycleOwner,
        effects: EffectsOwner,
        *,
        wire: WireCodec | None = None,
    ) -> None:
        self.transport = transport
        self.identity = identity
        self.profiles = profiles
        self.lifecycle = lifecycle
        self.effects = effects
        self.wire: WireCodec = wire if wire is not None else SharedWire()
        self._lock = RLock()

    def _credential(self, role: str, own: dict[str, Any] | None = None) -> Credential:
        value = self.identity(role)
        if not isinstance(value, Credential):
            raise Refused("public-credential-descriptor-required")
        if own is not None and value.public_key != own["public_key"]:
            raise Refused("credential-identity-drift")
        return value

    def _available(self) -> None:
        if self.transport.available() is not True:
            raise Refused("registered-route-unavailable")

    def _rpc(
        self,
        capability: str,
        payload: dict[str, Any],
        role: str,
        own: dict[str, Any] | None = None,
        mutate: bool = False,
        validate: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self._available()
        credential = self._credential(role, own)

        def invoke() -> dict[str, Any]:
            result = self.transport.call(capability, deepcopy(payload), credential)
            try:
                encode(result)
                return validate(result) if validate else result
            except Exception as exc:
                if mutate:
                    raise UnknownEffect("mutation-response-not-confirmed") from exc
                raise

        if mutate:
            out: dict[str, Any] = self.effects.execute(capability, invoke)
            return out
        return invoke()

    def request(self, value: Any) -> dict[str, Any]:
        record = peer(value)
        with self._lock:
            return self._rpc(
                "gateway-request",
                {"peer": record},
                "request",
                mutate=True,
                validate=lambda result: self.wire.response(result, record),
            )

    def pending(self, own: Any) -> dict[str, Any]:
        record = peer(own)

        def validate(result: dict[str, Any]) -> dict[str, Any]:
            checked = fields(result, ("schema", "pending"))
            if (
                type(checked["schema"]) is not int
                or checked["schema"] != 1
                or not isinstance(checked["pending"], list)
            ):
                raise Refused("invalid-pending-response")
            rows = [self.wire.checked_request(row) for row in checked["pending"]]
            roster([row["peer"] for row in rows])
            return {"schema": 1, "pending": rows}

        with self._lock:
            return self._rpc(
                "gateway-peer",
                {"operation": "pending"},
                "peer",
                record,
                validate=validate,
            )

    def approve(self, own: Any, pending_request: Any) -> dict[str, Any]:
        record = peer(own)
        exact = self.wire.checked_request(pending_request)
        payload = {"operation": "approve", **{k: exact[k] for k in ("request_id", "fingerprint")}}
        with self._lock:
            return self._rpc(
                "gateway-peer",
                payload,
                "peer",
                record,
                True,
                lambda result: self._active(result, exact["peer"]),
            )

    def recover(
        self,
        value: Any,
        fingerprint: str,
        *,
        confirm: bool,
        reason: str,
    ) -> dict[str, Any]:
        record = peer(value)
        if confirm is not True or fingerprint != self.wire.request(record)["fingerprint"]:
            raise Refused("exact-confirmed-recovery-required")
        text(reason, 256)
        payload = {"peer": record, "fingerprint": fingerprint, "confirm": True, "reason": reason}
        with self._lock:
            return self._rpc(
                "gateway-recovery",
                payload,
                "recovery",
                mutate=True,
                validate=lambda result: self._active(result, record),
            )

    def _active(self, value: Any, expected: dict[str, Any]) -> dict[str, Any]:
        result = self.wire.response(value, expected)
        if result["status"] != "active":
            raise Refused("activation-not-confirmed")
        return result

    @staticmethod
    def _confirmed(callback: Callable[[], bool]) -> bool:
        if callback() is not True:
            raise UnknownEffect("owner-completion-not-confirmed")
        return True

    def restore(self, own: Any, selected: Any) -> dict[str, Any]:
        """Apply selected profiles and verify route; never request or recover."""
        record = peer(own)
        wanted = roster(selected)
        if record not in wanted:
            raise Refused("own-peer-not-selected")
        with self._lock:
            if self.effects.blocked:
                return {"status": "unknown", "ready": False, "reason": "owner-reconciliation-required"}
            stage = "directory"
            try:
                self._available()
                credential = self._credential("peer", record)
                received = self.transport.call("gateway-peer", {"operation": "directory"}, credential)
                selected_directory = directory(received, wanted, record)
                stage = "profiles"
                self.effects.execute(
                    "profiles-apply",
                    lambda: self._confirmed(lambda: self.profiles.apply(deepcopy(selected_directory))),
                )
                stage = "health"
                if self.lifecycle.ready() is not True:
                    return {"status": "pending", "ready": False, "reason": "owner-not-ready"}
                stage = "self-route"
                proof = self.lifecycle.prove(deepcopy(record), credential)
                expected = {k: record[k] for k in ("machine", "public_key", "host_key")}
                fields(proof, expected)
                if proof != expected:
                    raise Refused("self-route-identity-mismatch")
                stage = "finalize"
                self.effects.execute(
                    "owner-finalize",
                    lambda: self._confirmed(lambda: self.lifecycle.finalize(deepcopy(selected_directory))),
                )
                stage = "final-health"
                if self.lifecycle.ready() is not True:
                    return {"status": "pending", "ready": False, "reason": "final-owner-not-ready"}
                return {"status": "ready", "ready": True, "peers": selected_directory["peers"]}
            except UnknownEffect:
                return {"status": "unknown", "ready": False, "reason": stage + "-effect-unknown"}
            except Exception:
                return {"status": "failed", "ready": False, "reason": stage + "-failed"}
