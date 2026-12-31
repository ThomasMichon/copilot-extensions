"""Synthetic owner-to-broker reads through the canonical protected cache boundary."""

from __future__ import annotations

import ssl
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from agent_vault.cache import PersistentCache
from agent_vault.central_read_backup import ProtectedBackup
from agent_vault.central_read_broker import Binding, CentralReadBroker, Grant
from agent_vault.central_read_client import CentralReadClient, Enrollment, MachineIdentity
from agent_vault.central_read_protocol import (
    METHOD,
    PATH,
    AuditEvent,
    Outcome,
    TemporarilyUnavailable,
)
from agent_vault.service_cache_store import ServiceCacheStore

ORIGIN = "https://vault.example.test"
VALUE = "synthetic-field-value"


class FixtureCipher:
    def encrypt(self, body: bytes) -> bytes:
        return b"fixture:" + body[::-1]

    def decrypt(self, body: bytes) -> bytes:
        if not body.startswith(b"fixture:"):
            raise ValueError("Invalid fixture ciphertext")
        return body[len(b"fixture:") :][::-1]


@dataclass
class Fixture:
    central: ServiceCacheStore
    local: PersistentCache
    grant: Grant | None
    identity: MachineIdentity
    enrollment: Enrollment
    wall: float = 1000.0
    broker_offset: float = 0.0
    policy_epoch: int = 3
    elapsed: float = 100.0
    failure: Exception | None = None
    audit_allowed: bool = True
    events: list[AuditEvent] = field(default_factory=list)
    inspect_reply: Callable[[dict[str, object]], object] = dict

    def audit(self, event: AuditEvent) -> bool:
        self.events.append(event)
        return self.audit_allowed

    def authenticate(self, identity: str) -> Grant | None:
        return self.grant if identity == "synthetic-admission" else None

    def broker(self) -> CentralReadBroker:
        return CentralReadBroker(
            binding=Binding("canary", self.central, "fixture", 30, 20),
            policy_epoch=self.policy_epoch,
            authenticate=self.authenticate,
            audit=self.audit,
            wall=self.broker_wall,
        )

    def broker_wall(self) -> float:
        return self.wall + self.broker_offset

    def transport(
        self,
        origin: str,
        method: str,
        path: str,
        identity: str,
        body: dict[str, object],
    ) -> object:
        assert (origin, method, path) == (ORIGIN, METHOD, PATH)
        if self.failure is not None:
            raise self.failure
        return self.inspect_reply(self.broker().handle(method, path, identity, body))

    def client(self) -> CentralReadClient:
        return CentralReadClient(
            enabled=True,
            enrollment=self.enrollment,
            transport=self.transport,
            identity=lambda: self.identity,
            backup=ProtectedBackup(lambda: self.local),
            audit=self.audit,
            wall=lambda: self.wall,
            elapsed=lambda: self.elapsed,
        )


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
    monkeypatch.setenv("AGENT_VAULT_CACHE", "1")
    monkeypatch.setenv("AGENT_VAULT_HOME", str(tmp_path / "home"))

    def cache_at(name: str) -> PersistentCache:
        cache = PersistentCache(tmp_path / name)
        cache._base_dir.mkdir()
        cache._key_file.write_bytes(b"fixture-marker")
        cipher = FixtureCipher()
        monkeypatch.setattr(cache, "_get_fernet", lambda **_kwargs: cipher)
        return cache

    monkeypatch.setattr("agent_vault.kek.is_wrapped", lambda _blob: True)
    central = ServiceCacheStore(cache_at("central"), str(tmp_path / "fixture.kdbx"), "Approved")
    fixture = Fixture(
        central,
        cache_at("local"),
        Grant("machine", 2, 1100, "canary", offline_allowed=True),
        MachineIdentity(2, "synthetic-admission"),
        Enrollment(ORIGIN, "canary", "machine", 2, 3, 10),
    )
    monkeypatch.setattr("agent_vault.service_cache_store.time.time", fixture.broker_wall)
    assert central.put("fixture", "password", VALUE, 4) == 4
    return fixture


def test_scoped_delivery_followed_by_backup_hit(rig: Fixture) -> None:
    client = rig.client()
    result = client.read("canary")
    assert (result.outcome, result.value) == (Outcome.OK, VALUE)
    assert VALUE not in repr(result)
    assert VALUE.encode() not in rig.local._cache_file.read_bytes()

    rig.failure = TemporarilyUnavailable()
    rig.wall += 5
    rig.elapsed += 5
    result = client.read("canary")
    assert (result.outcome, result.value) == (Outcome.OFFLINE, VALUE)
    assert [event.outcome for event in rig.events] == [Outcome.OK, Outcome.OK, Outcome.OFFLINE]
    assert all(VALUE not in repr(event) for event in rig.events)
    assert all("synthetic-admission" not in repr(event) for event in rig.events)


def test_disabled_and_unenrolled_routes_never_call_dependencies(rig: Fixture) -> None:
    def unexpected() -> MachineIdentity:
        pytest.fail("disabled route accessed machine identity")

    client = CentralReadClient(enrollment=rig.enrollment, identity=unexpected)
    assert client.read("canary").outcome is Outcome.REFUSED
    assert client.read("another").outcome is Outcome.LOCAL
    assert CentralReadClient(identity=unexpected).read("canary").outcome is Outcome.LOCAL
    with pytest.raises(ValueError, match="requires an enrollment"):
        CentralReadClient(enabled=True, identity=unexpected)
    assert rig.events == []
    assert not rig.local._cache_file.exists()


def test_broker_admits_only_the_fixed_route_and_granted_binding(
    rig: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"version": 1, "request_id": "test", "binding": "canary"}
    broker = rig.broker()
    monkeypatch.setattr(rig.central, "record", lambda *_a, **_kw: pytest.fail("unadmitted read"))
    assert broker.handle("GET", PATH, rig.identity.value, payload) == {}
    assert broker.handle(METHOD, "/vault/v1/other", rig.identity.value, payload) == {}
    assert (
        broker.handle(METHOD, PATH, rig.identity.value, {**payload, "binding": "other"})["outcome"]
        == Outcome.BINDING_DENIED
    )


@pytest.mark.parametrize(
    ("which", "expected"),
    [
        ("bad_token", Outcome.IDENTITY_DENIED),
        ("revoked", Outcome.IDENTITY_DENIED),
        ("wrong_binding", Outcome.BINDING_DENIED),
        ("expired", Outcome.IDENTITY_DENIED),
    ],
)
def test_denial_fences_existing_backup(
    rig: Fixture,
    which: str,
    expected: Outcome,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    assert rig.grant is not None
    if which == "bad_token":
        rig.identity = MachineIdentity(2, "unrecognized")
    elif which == "revoked":
        rig.grant = None
    elif which == "wrong_binding":
        rig.grant = replace(rig.grant, binding="different")
    else:
        rig.grant = replace(rig.grant, expires_at=1000)
    monkeypatch.setattr(rig.central, "record", lambda *_a, **_kw: pytest.fail("unadmitted read"))
    assert client.read("canary").outcome is expected
    assert ProtectedBackup(lambda: rig.local).load(rig.enrollment.cache_scope) == {"fenced": True}
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


def test_failed_fence_blocks_offline_but_not_later_online_authorization(
    rig: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    grant = rig.grant
    rig.grant = None
    with monkeypatch.context() as patch:
        patch.setattr(rig.local, "_write_store_unlocked", lambda _store: False)
        assert client.read("canary").outcome is Outcome.IDENTITY_DENIED
    rig.grant = grant
    assert client.read("canary").outcome is Outcome.OK
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


@pytest.mark.parametrize(("wall", "elapsed"), [(1010, 102), (1002, 110), (999, 102), (1002, 99)])
def test_offline_deadline_or_clock_regression_refuses(
    rig: Fixture,
    wall: float,
    elapsed: float,
) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.failure = TemporarilyUnavailable()
    rig.wall += 2
    rig.elapsed += 2
    assert client.read("canary").outcome is Outcome.OFFLINE
    rig.wall, rig.elapsed = wall, elapsed
    assert client.read("canary").value is None


@pytest.mark.parametrize("cutoff", ["identity", "service"])
def test_shorter_identity_or_service_expiry_wins(rig: Fixture, cutoff: str) -> None:
    assert rig.grant is not None
    if cutoff == "identity":
        rig.grant = replace(rig.grant, expires_at=1005)
    else:
        rig.wall = 1025
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.failure = TemporarilyUnavailable()
    rig.wall += 3
    rig.elapsed += 3
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


@pytest.mark.parametrize("offset", [-1.75, 1.75])
def test_correlated_read_accepts_bounded_skew_but_shrinks_offline_lease(
    rig: Fixture,
    offset: float,
) -> None:
    rig.wall = 1003.0
    rig.broker_offset = offset
    assert rig.grant is not None
    rig.grant = replace(rig.grant, expires_at=1007)
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.failure = TemporarilyUnavailable()
    rig.wall = 1004.999
    assert client.read("canary").outcome is Outcome.OFFLINE
    rig.wall = 1005.0
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


@pytest.mark.parametrize("transit", [0.0, 0.75])
def test_excess_fractional_skew_never_uses_existing_backup(
    rig: Fixture,
    transit: float,
) -> None:
    rig.wall = 1000.1
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.broker_offset = 2.5

    def arrive(reply: dict[str, object]) -> object:
        rig.wall += transit
        return reply

    rig.inspect_reply = arrive
    assert client.read("canary").outcome is Outcome.REFUSED
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


@pytest.mark.parametrize(
    "elapsed_after_transport", [115.0, float("nan")], ids=["qualified", "lost"]
)
def test_wall_clock_rollback_cannot_hide_a_response_past_its_deadline(
    rig: Fixture,
    elapsed_after_transport: float,
) -> None:
    assert rig.grant is not None
    rig.grant = replace(rig.grant, expires_at=1010)

    def delayed_reply(reply: dict[str, object]) -> object:
        rig.elapsed = elapsed_after_transport
        rig.wall += 1
        return reply

    rig.inspect_reply = delayed_reply
    client = rig.client()
    assert client.read("canary").outcome is Outcome.REFUSED
    rig.elapsed = 115.0
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE
    assert not rig.local._cache_file.exists()


def test_missing_initial_elapsed_sample_refuses_before_transport(rig: Fixture) -> None:
    rig.elapsed = float("nan")

    def unexpected_reply(reply: dict[str, object]) -> object:
        pytest.fail("unqualified clock must not reach the broker")

    rig.inspect_reply = unexpected_reply
    result = rig.client().read("canary")
    assert (result.outcome, result.value) == (Outcome.REFUSED, None)
    assert [event.outcome for event in rig.events] == [Outcome.REFUSED]
    assert not rig.local._cache_file.exists()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("synthetic-p\u00e4ss", Outcome.OK),
        ("\u00e4" * 4097, Outcome.REFUSED),
        ("\ud800", Outcome.REFUSED),
    ],
)
def test_credential_values_are_bounded_by_utf8_bytes(
    rig: Fixture,
    value: str,
    expected: Outcome,
) -> None:
    assert rig.central.put("fixture", "password", value, 5) == 5
    client = rig.client()
    result = client.read("canary")
    assert result.outcome is expected
    if expected is Outcome.OK:
        assert result.value == value
        rig.failure = TemporarilyUnavailable()
        assert client.read("canary").value == value
    else:
        assert result.value is None


def test_central_miss_never_unlocks_or_uses_backup(rig: Fixture) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    assert rig.central.invalidate("fixture", "password")
    assert client.read("canary").outcome is Outcome.NO_VALUE
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


@pytest.mark.parametrize(
    "mode",
    ["replay", "malformed", "installation", "epoch", "revision", "tls"],
)
def test_invalid_response_cannot_trigger_backup(rig: Fixture, mode: str) -> None:
    client = rig.client()
    saved: dict[str, object] = {}

    def capture(reply: dict[str, object]) -> object:
        saved.update(reply)
        return reply

    rig.inspect_reply = capture
    assert client.read("canary").outcome is Outcome.OK
    if mode == "tls":
        rig.failure = ssl.SSLError("synthetic TLS fault")
    else:

        def mutate(reply: dict[str, object]) -> object:
            match mode:
                case "replay":
                    return saved
                case "malformed":
                    return {**reply, "extra": None}
                case _:
                    lease = reply["lease"]
                    assert isinstance(lease, dict)
                    key, value = {
                        "installation": ("installation", "other"),
                        "epoch": ("policy_epoch", 2),
                        "revision": ("revision", 3),
                    }[mode]
                    return {**reply, "lease": {**lease, key: value}}

        rig.inspect_reply = mutate
    assert client.read("canary").outcome is Outcome.REFUSED
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


def test_authenticated_temporary_unavailability_allows_backup(
    rig: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK

    def temporarily_unavailable(*_args: object, **_kwargs: object) -> None:
        raise TemporarilyUnavailable()

    monkeypatch.setattr(rig.central, "record", temporarily_unavailable)
    assert client.read("canary").outcome is Outcome.OFFLINE
    assert [event.outcome for event in rig.events[-2:]] == [Outcome.UNAVAILABLE, Outcome.OFFLINE]


@pytest.mark.parametrize(
    "change",
    ["offline_disabled", "installation", "generation", "policy", "shorter_expiry", "race"],
)
def test_authenticated_outage_requires_current_matching_offline_grant(
    rig: Fixture,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    grant = rig.grant
    assert grant is not None
    if change == "policy":
        rig.policy_epoch += 1
    elif change != "race":
        rig.grant = {
            "offline_disabled": replace(grant, offline_allowed=False),
            "installation": replace(grant, installation="other"),
            "generation": replace(grant, generation=3),
            "shorter_expiry": replace(grant, expires_at=1005),
        }[change]

    def temporarily_unavailable(*_args: object, **_kwargs: object) -> None:
        if change == "race":
            rig.grant = replace(grant, offline_allowed=False)
        raise TemporarilyUnavailable()

    monkeypatch.setattr(rig.central, "record", temporarily_unavailable)
    assert client.read("canary").outcome is Outcome.REFUSED
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


def test_owner_restart_and_replaced_local_generation_have_no_offline_witness(rig: Fixture) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.failure = TemporarilyUnavailable()
    assert rig.client().read("canary").outcome is Outcome.UNAVAILABLE
    rig.identity = MachineIdentity(3, "synthetic-replacement")
    assert client.read("canary").outcome is Outcome.REFUSED


def test_older_ciphertext_cannot_replace_the_latest_online_delivery(rig: Fixture) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    earlier = rig.local._cache_file.read_bytes()
    assert client.read("canary").outcome is Outcome.OK
    rig.local._cache_file.write_bytes(earlier)
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE


def test_unreadable_ciphertext_is_preserved_and_online_read_still_works(rig: Fixture) -> None:
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.local._cache_file.write_bytes(b"synthetic unreadable ciphertext")
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE
    rig.failure = None
    assert client.read("canary").outcome is Outcome.OK
    assert rig.local._cache_file.read_bytes() == b"synthetic unreadable ciphertext"


def test_online_only_grant_leaves_cache_untouched(rig: Fixture) -> None:
    assert rig.grant is not None
    rig.grant = replace(rig.grant, offline_allowed=False)
    client = rig.client()
    assert client.read("canary").outcome is Outcome.OK
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.UNAVAILABLE
    assert not rig.local._cache_file.exists()


def test_audit_failure_refuses_online_and_offline_issuance(rig: Fixture) -> None:
    client = rig.client()
    rig.audit_allowed = False
    assert client.read("canary").outcome is Outcome.REFUSED
    assert not rig.local._cache_file.exists()
    rig.audit_allowed = True
    assert client.read("canary").outcome is Outcome.OK
    rig.audit_allowed = False
    rig.failure = TemporarilyUnavailable()
    assert client.read("canary").outcome is Outcome.REFUSED
