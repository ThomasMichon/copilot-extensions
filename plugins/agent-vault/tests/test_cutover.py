"""Drain-safe cutover handoff mechanism (#743).

Covers the security-critical secret handoff in isolation: building/applying the
minimal warm-state payload, the round-trip that warms a fresh generation with no
re-unlock, and the owner-gated-transport enforcement on the ``handoff-export``
daemon action (the master password is never served over loopback TCP).
"""

from __future__ import annotations

import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_vault import cutover, service
from agent_vault.service import VaultService

ExpiringVault = tuple[VaultService, str, list[float]]


def _unlocked_service(kpdb: str, password: str) -> VaultService:
    svc = VaultService()
    svc.cli.set_password(kpdb, password)
    svc._password_set_at[kpdb] = time.time()
    return svc


@pytest.fixture
def expiring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> ExpiringVault:
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(service, "PASSWORD_TTL", 600)
    kpdb = str(tmp_path / "fixture.kdbx")
    vault = _unlocked_service(kpdb, "fixture-master")
    vault._default_kpdb = kpdb
    return vault, kpdb, clock


def test_build_payload_carries_unlocked_masters(tmp_path: Path) -> None:
    kpdb = str(tmp_path / "v.kdbx")
    svc = _unlocked_service(kpdb, "s3cret")
    svc.ttl_override = 0
    payload = cutover.build_handoff_payload(svc)
    assert payload["master_passwords"] == {kpdb: "s3cret"}
    assert kpdb in payload["password_set_at"]
    assert payload["ttl_override"] == 0


def test_build_payload_empty_when_locked() -> None:
    svc = VaultService()  # nothing unlocked
    payload = cutover.build_handoff_payload(svc)
    assert payload["master_passwords"] == {}
    assert payload["password_set_at"] == {}


def test_roundtrip_warms_new_generation_without_reunlock(tmp_path: Path) -> None:
    kpdb = str(tmp_path / "v.kdbx")
    old = _unlocked_service(kpdb, "master-pw")
    old.ttl_override = 0

    new = VaultService()
    assert not new.cli.has_password(kpdb)  # cold

    warmed = cutover.apply_handoff_payload(new, cutover.build_handoff_payload(old))
    assert warmed == 1
    # The new generation is unlocked with no re-unlock, same password + TTL policy.
    assert new.cli.has_password(kpdb)
    assert new.cli.get_password(kpdb) == "master-pw"
    assert kpdb in new._password_set_at
    assert new.ttl_override == 0


@pytest.mark.parametrize("incoming_ttl", (0, 600))
def test_versioned_auth_handoff_preserves_expiration_across_policy_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incoming_ttl: int,
) -> None:
    from agent_vault import service

    now = time.time()
    kpdb = str(tmp_path / "v.kdbx")
    old = _unlocked_service(kpdb, "fixture-master")
    old._password_set_at[kpdb] = now - 100
    monkeypatch.setattr(old, "password_ttl", 300)
    payload = cutover.build_auth_state(old)
    assert payload["passwords"][kpdb]["expires_at"] == now + 200
    monkeypatch.setattr(service, "PASSWORD_TTL", incoming_ttl)
    new = VaultService()
    assert cutover.apply_auth_state(new, payload) == 1
    assert new.cli.get_password(kpdb) == "fixture-master"
    assert new._password_set_at[kpdb] == now - 100
    assert new._password_handoff_deadlines[kpdb] == now + 200
    monkeypatch.setattr(time, "time", lambda: now + 201)
    new._check_password_ttl()
    assert not new.cli.has_password(kpdb)


def test_versioned_auth_handoff_does_not_export_or_revive_expired_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    kpdb = str(tmp_path / "v.kdbx")
    old = _unlocked_service(kpdb, "fixture-master")
    old._password_set_at[kpdb] = now - 100
    monkeypatch.setattr(old, "password_ttl", 1)
    assert cutover.build_auth_state(old)["passwords"] == {}
    monkeypatch.setattr(old, "password_ttl", 300)
    payload = cutover.build_auth_state(old)
    monkeypatch.setattr(time, "time", lambda: now + 201)
    new = VaultService()
    assert cutover.apply_auth_state(new, payload) == 0
    assert not new.cli.has_password(kpdb)


@pytest.mark.parametrize("version", (None, 0, 2, True, "1"))
def test_versioned_auth_handoff_refuses_a_nonoverlapping_contract(version: object) -> None:
    new = VaultService()
    assert cutover.apply_auth_state(new, {
        "contract": cutover.AUTH_STATE_CONTRACT, "version": version,
        "passwords": {"/fixture.kdbx": {
            "password": "fixture-master", "set_at": time.time() - 1, "expires_at": None,
        }},
    }) == 0
    assert new.cli.unlocked_vaults() == []


@pytest.mark.parametrize("versions,expected", (([1], 1), ([0, 1, 2], 1), ([2], None), ([True], None)))
def test_auth_handoff_negotiates_only_a_common_typed_version(
    versions: list[int], expected: int | None,
) -> None:
    assert cutover.negotiate_auth_state(versions) == expected


def test_apply_is_defensive_against_malformed() -> None:
    svc = VaultService()
    assert cutover.apply_handoff_payload(svc, {}) == 0
    assert cutover.apply_handoff_payload(svc, {"master_passwords": "nope"}) == 0
    assert cutover.apply_handoff_payload(svc, None) == 0
    # A malformed entry is skipped, a valid sibling still applies.
    masters = {"": "x", "/a.kdbx": 5, "/b.kdbx": "ok"}
    n = cutover.apply_handoff_payload(svc, {
        "master_passwords": masters,
        "password_set_at": dict.fromkeys(masters, time.time() - 1),
        "password_expires_at": dict.fromkeys(masters),
    })
    assert n == 1
    assert svc.cli.get_password("/b.kdbx") == "ok"


def test_apply_ignores_malformed_ttl_override() -> None:
    svc = VaultService()
    svc.ttl_override = None
    # A non-int (or bool) ttl_override must not corrupt the daemon's TTL policy.
    bad: object
    for bad in ("300", 1.5, True, [], {}):
        cutover.apply_handoff_payload(svc, {"ttl_override": bad})
        assert svc.ttl_override is None
    # A real int (including 0 = persistent) is adopted.
    cutover.apply_handoff_payload(svc, {"ttl_override": 0})
    assert svc.ttl_override == 0


def test_handoff_export_refused_over_tcp(tmp_path: Path) -> None:
    kpdb = str(tmp_path / "v.kdbx")
    svc = _unlocked_service(kpdb, "pw")
    resp = cutover.handoff_export_response(svc, transport="tcp")
    assert resp["ok"] is False and resp["refused"] is True
    assert "handoff" not in resp  # the secret is NOT in the refusal


def test_handoff_export_allowed_over_owner_gated(tmp_path: Path) -> None:
    kpdb = str(tmp_path / "v.kdbx")
    svc = _unlocked_service(kpdb, "pw")
    # Only the AF_UNIX socket is a proven owner-gated transport today.
    resp = cutover.handoff_export_response(
        svc, transport="unix", receiver_versions=[1],
    )
    assert resp["ok"] is True
    assert resp["handoff"]["master_passwords"] == {kpdb: "pw"}
    # The named pipe is NOT trusted for the master-secret handoff until its DACL
    # is hardened -- refused, no secret leaked.
    for transport in ("pipe", "tcp", "unknown"):
        refused = cutover.handoff_export_response(
            svc, transport=transport, receiver_versions=[1],
        )
        assert refused["ok"] is False and refused["refused"] is True
        assert "handoff" not in refused


def test_handle_request_gates_handoff_export(tmp_path: Path) -> None:
    kpdb = str(tmp_path / "v.kdbx")
    svc = _unlocked_service(kpdb, "pw")
    # Over TCP: refused, no secret leaked.
    tcp = svc.handle_request({"action": "handoff-export"}, transport="tcp")
    assert tcp["ok"] is False and tcp.get("refused") is True
    assert "handoff" not in tcp
    # Over the unix socket: served.
    unix = svc.handle_request(
        {"action": "handoff-export", "auth_state_versions": [1]}, transport="unix",
    )
    assert unix["ok"] is True
    assert unix["handoff"]["master_passwords"] == {kpdb: "pw"}
    # Default transport (unknown) is refused -- fail closed.
    unknown = svc.handle_request({"action": "handoff-export"})
    assert unknown["ok"] is False and unknown.get("refused") is True


@pytest.mark.parametrize("versions", [None, [], [True], ["1"], [2]])
def test_legacy_receiver_cannot_receive_passwords_without_deadline_support(
    expiring: ExpiringVault, versions: object,
) -> None:
    import json

    vault, kpdb, _clock = expiring
    vault.password_ttl = 120
    request: dict[str, object] = {"action": "handoff-export"}
    if versions is not None:
        request["auth_state_versions"] = versions
    response = json.loads(json.dumps(vault.handle_request(
        json.loads(json.dumps(request)), transport="unix",
    )))
    assert response["ok"] is False and response["refused"] is True
    assert "deadlines" in response["error"]
    # A rollback reader ignores the deadline map and uses its old 3600s policy.
    legacy = VaultService()
    legacy.password_ttl = 3600
    for database, password in response.get("handoff", {}).get("master_passwords", {}).items():
        legacy.cli.set_password(database, password)
        legacy._password_set_at[database] = vault._password_set_at[database]
    assert not legacy.cli.has_password(kpdb)


def test_legacy_export_refuses_busy_custody_without_copying_a_master(
    expiring: ExpiringVault,
) -> None:
    vault, kpdb, clock = expiring
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with vault._credential_lock:
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as workers:
        holder = workers.submit(hold)
        try:
            assert held.wait(2)
            clock[0] += 600
            response = workers.submit(
                vault._handle_admitted_request,
                {"action": "handoff-export", "kpdb": kpdb, "auth_state_versions": [1]},
                transport="unix",
            ).result(timeout=1)
            assert response == {"ok": False, "retryable": True, "error": "service_busy"}
            assert "handoff" not in response
        finally:
            release.set()
        holder.result(timeout=2)
    vault._check_password_ttl()
    assert not vault.cli.has_password(kpdb)


@pytest.mark.parametrize("protocol", ["legacy", "versioned"])
def test_snapshot_expiry_cannot_export_partial_or_expired_state(
    expiring: ExpiringVault, monkeypatch: pytest.MonkeyPatch, protocol: str,
) -> None:
    vault, kpdb, clock = expiring
    entered, release = threading.Event(), threading.Event()
    original = vault.cli.get_password

    def read(database: str) -> str | None:
        password = original(database)
        entered.set()
        assert release.wait(5)
        return password

    monkeypatch.setattr(vault.cli, "get_password", read)
    with ThreadPoolExecutor(max_workers=2) as workers:
        if protocol == "legacy":
            pending = workers.submit(
                vault._handle_admitted_request,
                {"action": "handoff-export", "kpdb": kpdb, "auth_state_versions": [1]},
                transport="unix",
            )
        else:
            pending = workers.submit(cutover.build_auth_state, vault)
        try:
            assert entered.wait(2)
            clock[0] += 600
            workers.submit(vault._check_password_ttl).result(timeout=1)
            assert vault.cli.has_password(kpdb)
            assert vault._password_set_at[kpdb] == 1000.0
        finally:
            release.set()
        response = pending.result(timeout=2)
    if protocol == "legacy":
        payload = response["handoff"]
        assert payload["master_passwords"] == {} and payload["password_set_at"] == {}
        assert cutover.apply_handoff_payload(VaultService(), payload) == 0
    else:
        assert response["passwords"] == {}


def test_legacy_export_does_not_invent_an_unknown_password_clock(
    expiring: ExpiringVault,
) -> None:
    vault, _kpdb, _clock = expiring
    vault._password_set_at.clear()
    payload = cutover.build_handoff_payload(vault)
    assert payload["master_passwords"] == {} and payload["password_set_at"] == {}
    assert cutover.apply_handoff_payload(VaultService(), payload) == 0


def test_legacy_adoption_is_atomic_against_housekeeping(
    expiring: ExpiringVault, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, kpdb, clock = expiring
    entered, release = threading.Event(), threading.Event()
    clock[0] += 600
    original = vault.cli.set_password

    def install(database: str, password: str) -> None:
        original(database, password)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(vault.cli, "set_password", install)
    payload = {
        "master_passwords": {kpdb: "fixture-new-master"},
        "password_set_at": {kpdb: clock[0]},
        "password_expires_at": {kpdb: clock[0] + 600},
    }
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(cutover.apply_handoff_payload, vault, payload)
        try:
            assert entered.wait(2)
            workers.submit(vault._check_password_ttl).result(timeout=1)
            assert vault.cli.get_password(kpdb) == "fixture-new-master"
        finally:
            release.set()
        assert pending.result(timeout=2) == 1
    vault._check_password_ttl()
    assert vault.cli.has_password(kpdb) and vault._password_set_at[kpdb] == clock[0]


# -- Client-side export (installer -> outgoing daemon) -----------------------

def test_request_handoff_returns_none_when_daemon_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_vault.service.send_command", lambda request: None
    )
    assert cutover.request_handoff_from_running_daemon() is None


def test_request_handoff_returns_none_when_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_vault.service.send_command",
        lambda request: {"ok": False, "refused": True},
    )
    assert cutover.request_handoff_from_running_daemon() is None


def test_request_handoff_returns_none_on_transport_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(request: dict[str, Any]) -> None:
        raise OSError("dial failed")

    monkeypatch.setattr("agent_vault.service.send_command", _boom)
    assert cutover.request_handoff_from_running_daemon() is None


def test_request_handoff_returns_payload_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    handoff = {"master_passwords": {"/v.kdbx": "s3cret"}, "ttl_override": 0}
    monkeypatch.setattr(
        "agent_vault.service.send_command",
        lambda request: {"ok": True, "handoff": handoff},
    )
    assert cutover.request_handoff_from_running_daemon() == handoff


def test_request_handoff_sends_the_export_action(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, dict[str, Any]] = {}

    def _fake(request: dict[str, Any]) -> dict[str, Any]:
        seen["request"] = request
        return {"ok": True, "handoff": {}}

    monkeypatch.setattr("agent_vault.service.send_command", _fake)
    cutover.request_handoff_from_running_daemon()
    assert seen["request"] == {"action": "handoff-export", "auth_state_versions": [1]}


# -- Installer -> not-yet-running new generation (env var / stdin) -----------

def test_consume_pending_handoff_prefers_env_var_and_pops_it() -> None:
    payload = {"master_passwords": {"/v.kdbx": "pw"}}
    environ = {"AGENT_VAULT_HANDOFF_JSON": '{"master_passwords": {"/v.kdbx": "pw"}}'}
    result = cutover.consume_pending_handoff(environ=environ, stdin=io.StringIO(""))
    assert result == payload
    # Consumed -- never lingers in the environment a moment longer than needed.
    assert "AGENT_VAULT_HANDOFF_JSON" not in environ


def test_consume_pending_handoff_falls_back_to_stdin() -> None:
    environ: dict[str, str] = {}
    stdin = io.StringIO('{"ttl_override": 0}')
    result = cutover.consume_pending_handoff(environ=environ, stdin=stdin)
    assert result == {"ttl_override": 0}


def test_consume_pending_handoff_returns_none_when_nothing_pending() -> None:
    assert cutover.consume_pending_handoff(environ={}, stdin=io.StringIO("")) is None


def test_consume_pending_handoff_returns_none_on_malformed_json() -> None:
    environ = {"AGENT_VAULT_HANDOFF_JSON": "not json"}
    assert cutover.consume_pending_handoff(environ=environ, stdin=io.StringIO("")) is None
    # Still consumed even though malformed -- never leaves a stale value behind.
    assert "AGENT_VAULT_HANDOFF_JSON" not in environ


def test_consume_pending_handoff_returns_none_for_non_dict_json() -> None:
    environ = {"AGENT_VAULT_HANDOFF_JSON": "[1, 2, 3]"}
    assert cutover.consume_pending_handoff(environ=environ, stdin=io.StringIO("")) is None
