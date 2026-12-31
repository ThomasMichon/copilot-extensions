"""Scoped broker logic; neither grants nor cache selectors come from the request."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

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
from .service_cache_store import ServiceCacheStore


@dataclass(frozen=True)
class Binding:
    name: str
    cache: ServiceCacheStore
    entry: str = field(repr=False)
    cache_max_age: int
    offline_seconds: int = 0
    field_name: str = "password"

    def __post_init__(self) -> None:
        if (
            not identifier(self.name)
            or not number(self.cache_max_age)
            or type(self.offline_seconds) is not int
            or not 0 <= self.offline_seconds <= MAX_OFFLINE_SECONDS
        ):
            raise ValueError("Invalid central read binding")


@dataclass(frozen=True)
class Grant:
    installation: str
    generation: int
    expires_at: int
    binding: str
    offline_allowed: bool = False


class CentralReadBroker:
    def __init__(
        self,
        *,
        binding: Binding,
        policy_epoch: int,
        authenticate: Callable[[str], Grant | None],
        audit: Audit,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if not number(policy_epoch):
            raise ValueError("Invalid central read policy epoch")
        self._binding = binding
        self._epoch = policy_epoch
        self._authenticate = authenticate
        self._audit = audit
        self._wall = wall

    def handle(self, method: str, path: str, identity: str, body: object) -> dict[str, object]:
        request = ReadRequest.parse(body) if (method, path) == (METHOD, PATH) else None
        if request is None:
            audited(self._audit, AuditEvent(Outcome.REFUSED, None))
            return {}
        grant: Grant | None = None
        try:
            if isinstance(identity, str) and 0 < len(identity) <= 8192:
                grant = self._authenticate(identity)
            if (
                grant is None
                or not identifier(grant.installation)
                or not number(grant.generation)
                or not number(grant.expires_at)
                or grant.expires_at <= self._wall()
            ):
                reply = Reply(request, Outcome.IDENTITY_DENIED)
                grant = None
            elif request.binding != self._binding.name or request.binding != grant.binding:
                reply = Reply(request, Outcome.BINDING_DENIED)
            else:
                try:
                    reply = self._read(request, grant)
                except TemporarilyUnavailable:
                    reply = self._outage(request, grant, identity)
        except Exception:
            reply = Reply(request, Outcome.REFUSED)
        installation = (
            grant.installation
            if isinstance(grant, Grant) and identifier(grant.installation)
            else None
        )
        event = AuditEvent(reply.outcome, request, installation, self._epoch)
        return (reply if audited(self._audit, event) else Reply(request, Outcome.REFUSED)).wire()

    def _read(self, request: ReadRequest, grant: Grant) -> Reply:
        binding = self._binding
        record = binding.cache.record(
            binding.entry,
            binding.field_name,
            max_age_seconds=binding.cache_max_age,
        )
        if record is None:
            return Reply(request, Outcome.NO_VALUE)
        now = self._wall()
        expires = math.floor(record["cached_at_epoch"] + binding.cache_max_age)
        if now >= min(expires, grant.expires_at):
            return Reply(request, Outcome.NO_VALUE)
        offline = (
            min(math.floor(now) + binding.offline_seconds, expires, grant.expires_at)
            if binding.offline_seconds and grant.offline_allowed is True
            else None
        )
        lease = Lease(
            grant.installation,
            grant.generation,
            self._epoch,
            record["generation"],
            now,
            grant.expires_at,
            expires,
            offline,
        )
        reply = Reply(request, Outcome.OK, lease, record["value"])
        return Reply.parse(reply.wire(), request) or Reply(request, Outcome.REFUSED)

    def _outage(self, request: ReadRequest, grant: Grant, identity: str) -> Reply:
        if (
            grant.offline_allowed is not True
            or not self._binding.offline_seconds
            or self._authenticate(identity) != grant
        ):
            return Reply(request, Outcome.REFUSED)
        admission = OutageAdmission(
            grant.installation,
            grant.generation,
            self._epoch,
            grant.expires_at,
            self._wall(),
            offline_allowed=True,
        )
        reply = Reply(request, Outcome.UNAVAILABLE, admission=admission)
        return Reply.parse(reply.wire(), request) or Reply(request, Outcome.REFUSED)
