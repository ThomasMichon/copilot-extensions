"""Default-off, single-binding client for the local Vault owner."""

from __future__ import annotations

import math
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from .central_read_backup import Backup
from .central_read_protocol import (
    MAX_OFFLINE_SECONDS,
    METHOD,
    PATH,
    Audit,
    AuditEvent,
    Lease,
    OutageAdmission,
    Outcome,
    ReadRequest,
    Reply,
    TemporarilyUnavailable,
    audited,
    identifier,
    number,
)

Transport = Callable[[str, str, str, str, dict[str, object]], object]
_ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?(?::[0-9]{1,5})?")
_MAX_CLOCK_SKEW = 2


@dataclass(frozen=True)
class Enrollment:
    origin: str
    binding: str
    installation: str
    generation: int
    policy_epoch: int
    offline_seconds: int = 0

    def __post_init__(self) -> None:
        if (
            _ORIGIN.fullmatch(self.origin) is None
            or urlsplit(self.origin).port == 0
            or not identifier(self.binding)
            or not identifier(self.installation)
            or not number(self.generation)
            or not number(self.policy_epoch)
            or type(self.offline_seconds) is not int
            or not 0 <= self.offline_seconds <= MAX_OFFLINE_SECONDS
        ):
            raise ValueError("Invalid central read enrollment")

    @property
    def cache_scope(self) -> str:
        return f"{self.origin}/{self.installation}/{self.binding}"

    def matches(self, evidence: Lease | OutageAdmission) -> bool:
        return (evidence.installation, evidence.generation, evidence.policy_epoch) == (
            self.installation,
            self.generation,
            self.policy_epoch,
        )


@dataclass(frozen=True)
class ReadResult:
    outcome: Outcome
    value: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class MachineIdentity:
    generation: int
    value: str = field(repr=False)


@dataclass(frozen=True)
class _ReadTime:
    wall: float
    elapsed: float | None


@dataclass(frozen=True)
class _Witness:
    request: ReadRequest
    lease: Lease
    elapsed_deadline: float
    wall_deadline: float


def _boottime() -> float:
    if sys.platform == "linux":
        clock = getattr(time, "CLOCK_BOOTTIME", None)
        if clock is not None:
            return time.clock_gettime(clock)
    raise RuntimeError("Sleep-inclusive elapsed clock unavailable")


class CentralReadClient:
    def __init__(
        self,
        *,
        enabled: bool = False,
        enrollment: Enrollment | None = None,
        transport: Transport | None = None,
        identity: Callable[[], MachineIdentity] | None = None,
        backup: Backup | None = None,
        audit: Audit | None = None,
        wall: Callable[[], float] = time.time,
        elapsed: Callable[[], float] = _boottime,
    ) -> None:
        self._enabled = enabled is True
        if self._enabled and enrollment is None:
            raise ValueError("Enabled central read requires an enrollment")
        self._enrollment = enrollment
        self._transport = transport
        self._identity = identity
        self._backup = backup
        self._audit = audit
        self._wall = wall
        self._elapsed = elapsed
        self._lock = Lock()
        self._witness: _Witness | None = None
        self._revision = 0
        self._last_wall = 0.0
        self._last_elapsed = 0.0
        self._backup_blocked = False

    def read(self, binding: str) -> ReadResult:
        scope = self._enrollment
        if scope is None or binding != scope.binding:
            return ReadResult(Outcome.LOCAL)
        if not self._enabled:
            # Keep enrolled routes reserved, even when the owner disables transport.
            return ReadResult(Outcome.REFUSED)
        with self._lock:
            return self._read(scope)

    def _read(self, scope: Enrollment) -> ReadResult:
        request = ReadRequest(uuid4().hex, scope.binding)
        try:
            identity = self._identity() if self._identity is not None else None
        except Exception:
            return self._refuse(scope, request)
        start = self._request_start()
        if (
            start is None
            or identity is None
            or type(identity.generation) is not int
            or identity.generation != scope.generation
            or not isinstance(identity.value, str)
            or not 0 < len(identity.value) <= 8192
            or self._transport is None
        ):
            return self._refuse(scope, request)
        try:
            body = self._transport(scope.origin, METHOD, PATH, identity.value, request.wire())
        except TemporarilyUnavailable:
            return self._outage(scope, request)
        except Exception:
            return self._refuse(scope, request)
        reply = Reply.parse(body, request)
        if reply is None:
            return self._refuse(scope, request)
        if reply.outcome is Outcome.UNAVAILABLE:
            admission = reply.admission
            if (
                admission is None
                or not scope.matches(admission)
                or (
                    self._witness is not None
                    and admission.identity_expires_at != self._witness.lease.identity_expires_at
                )
                or self._validated_time(start, admission.issued_at, admission.identity_expires_at)
                is None
            ):
                return self._refuse(scope, request)
            return self._outage(scope, request)
        if reply.outcome is not Outcome.OK:
            return self._refuse(scope, request, reply.outcome)

        lease = reply.lease
        if lease is None or not scope.matches(lease) or lease.revision < self._revision:
            return self._refuse(scope, request)
        expires = min(lease.expires_at, lease.identity_expires_at)
        now = self._validated_time(start, lease.issued_at, expires)
        if now is None:
            return self._refuse(scope, request)
        self._revision = lease.revision
        self._witness = None
        if not self._audit_outcome(scope, request, Outcome.OK):
            return ReadResult(Outcome.REFUSED)
        self._remember(scope, reply, lease, now)
        delivered = self._request_time(start)
        if delivered is None or delivered.wall + _MAX_CLOCK_SKEW >= expires:
            return self._refuse(scope, request)
        return ReadResult(Outcome.OK, reply.value)

    def _request_start(self) -> _ReadTime | None:
        elapsed, wall = self._elapsed_time(), self._wall_time()
        return _ReadTime(wall, elapsed) if wall is not None else None

    def _request_time(self, start: _ReadTime) -> _ReadTime | None:
        wall = self._wall_time()
        if wall is None:
            return None
        if start.elapsed is None:
            return _ReadTime(wall, None)
        elapsed = self._elapsed_time()
        if elapsed is None:
            return None
        return _ReadTime(max(wall, start.wall + (elapsed - start.elapsed)), elapsed)

    def _validated_time(self, start: _ReadTime, issued: float, expires: int) -> _ReadTime | None:
        now = self._request_time(start)
        # Bound skew against both ends of the interval; transit cannot hide a fast broker.
        if (
            now is None
            or not now.wall - _MAX_CLOCK_SKEW <= issued <= start.wall + _MAX_CLOCK_SKEW
            or now.wall + _MAX_CLOCK_SKEW >= expires
        ):
            return None
        return now

    def _remember(self, scope: Enrollment, reply: Reply, lease: Lease, now: _ReadTime) -> None:
        if (
            self._backup is None
            or self._backup_blocked
            or not scope.offline_seconds
            or lease.offline_until is None
            or now.wall + _MAX_CLOCK_SKEW >= lease.offline_until
            or now.elapsed is None
        ):
            return
        wall_deadline = min(
            now.wall + scope.offline_seconds, lease.offline_until - _MAX_CLOCK_SKEW
        )
        ttl = wall_deadline - now.wall
        try:
            self._backup.replace(
                scope.cache_scope,
                {"origin": scope.origin, "reply": reply.wire()},
            )
        except Exception:
            return
        self._witness = _Witness(reply.request, lease, now.elapsed + ttl, wall_deadline)

    def _outage(self, scope: Enrollment, request: ReadRequest) -> ReadResult:
        witness = self._witness
        if witness is not None and self._backup is not None and not self._backup_blocked:
            try:
                record = self._backup.load(scope.cache_scope)
            except Exception:
                record = None
            if (
                record is not None
                and record.keys() == {"origin", "reply"}
                and record["origin"] == scope.origin
                and self._lease_live(witness)
                and (reply := Reply.parse(record["reply"], witness.request)) is not None
                and reply.lease == witness.lease
                and self._audit_outcome(scope, request, Outcome.OFFLINE)
                and self._lease_live(witness)
            ):
                return ReadResult(Outcome.OFFLINE, reply.value)
            self._witness = None
        if not self._audit_outcome(scope, request, Outcome.UNAVAILABLE):
            return ReadResult(Outcome.REFUSED)
        return ReadResult(Outcome.UNAVAILABLE)

    def _lease_live(self, witness: _Witness) -> bool:
        wall, elapsed = self._wall_time(), self._elapsed_time()
        return (
            wall is not None
            and elapsed is not None
            and wall < witness.wall_deadline
            and elapsed < witness.elapsed_deadline
        )

    def _refuse(
        self,
        scope: Enrollment,
        request: ReadRequest,
        result: Outcome = Outcome.REFUSED,
    ) -> ReadResult:
        self._witness = None
        if result in {Outcome.IDENTITY_DENIED, Outcome.BINDING_DENIED, Outcome.NO_VALUE}:
            if self._backup is not None and scope.offline_seconds and not self._backup_blocked:
                try:
                    self._backup.replace(scope.cache_scope, {"fenced": True})
                except Exception:
                    self._backup_blocked = True
        if not self._audit_outcome(scope, request, result):
            return ReadResult(Outcome.REFUSED)
        return ReadResult(result)

    def _audit_outcome(self, scope: Enrollment, request: ReadRequest, outcome: Outcome) -> bool:
        return self._audit is not None and audited(
            self._audit,
            AuditEvent(outcome, request, scope.installation, scope.policy_epoch),
        )

    def _wall_time(self) -> float | None:
        try:
            wall = self._wall()
            if math.isfinite(wall) and wall > 0 and wall >= self._last_wall:
                self._last_wall = wall
                return wall
        except Exception:
            self._witness = None
            return None
        self._witness = None
        return None

    def _elapsed_time(self) -> float | None:
        try:
            elapsed = self._elapsed()
            if math.isfinite(elapsed) and elapsed >= self._last_elapsed:
                self._last_elapsed = elapsed
                return elapsed
        except Exception:
            self._witness = None
            return None
        self._witness = None
        return None
