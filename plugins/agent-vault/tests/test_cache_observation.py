"""Observation exercises real protected I/O and dispatch, without maintenance."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import TYPE_CHECKING, Any

import pytest

from agent_vault import (
    cache, cache_machine, cache_observation, cache_recovery, cli, config, service,
    service_cache_epochs,
)
from agent_vault.cache_dpapi import CacheDecryptionUnavailable, DpapiCacheCipher
from agent_vault.cache_observation_contract import CONTRACT, describe, valid_snapshot
from agent_vault.rendezvous import Endpoint
from agent_vault.service_cache_store import ServiceCacheStore
from agent_vault.service_connections import VaultConnections
from agent_vault.ssh_key_files import _write as write_protected

if TYPE_CHECKING:
    from test_cache_targets import selected as selected, write
    from test_service_cache import cached_service as cached_service
else:
    from .test_cache_targets import selected as selected, write
    from .test_service_cache import cached_service as cached_service

ServiceFixture = tuple[service.VaultService, cache.PersistentCache, str, list[float]]


@pytest.fixture
def observation_service(cached_service: ServiceFixture) -> ServiceFixture:
    cached_service[1]._key_file.write_bytes(b"AVW1Rfixture-key")
    return cached_service


def files(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
        for path in root.rglob("*")
    }


def inspect(vault: service.VaultService, **options: Any) -> dict[str, Any]:
    return vault.handle_request({
        "action": "cache-observation", "expected_receiver": vault._cache_observation_receiver,
        "targets": [["entry", "password"]], "group": "Allowed", **options,
    })


def context(monkeypatch: pytest.MonkeyPatch, kpdb: str) -> None:
    monkeypatch.setattr(config, "resolve_context", lambda **_kw: config.ResolvedVault(
        None, kpdb, "Allowed", 10170, {"port": "fixture"},
    ))


def forbid_effects(
    monkeypatch: pytest.MonkeyPatch, vault: service.VaultService, persistent: cache.PersistentCache,
) -> None:
    def forbidden(*_args: Any, **_kw: Any) -> Any:
        pytest.fail("observation attempted credential/maintenance work")

    for owner, names in (
        (vault, ("ensure_unlocked", "_check_password_ttl")),
        (vault.cli, ("get_entry", "has_password", "status")),
        (persistent, ("_write_store_unlocked", "_write_key", "prepare")),
        (service_cache_epochs, ("guard", "revoke")),
        (ServiceCacheStore, ("record",)),
        (cli, ("ensure_service",)),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, forbidden)


def test_observation_preserves_rotation_fences_blocked_records_and_expired_auth(
    observation_service: ServiceFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, persistent, kpdb, clock = observation_service
    context(monkeypatch, kpdb)
    assert vault.handle_request({"action": "get", "entry": "entry", "group": "Allowed"})["ok"]
    assert persistent.begin_replace("Allowed/entry", "password", "fixture-candidate", 50)
    service_cache_epochs.revoke(persistent._root_dir, ServiceCacheStore(persistent, kpdb, "Allowed").database)
    vault._blocked_service_cache.add(ServiceCacheStore(persistent, kpdb, "Allowed").database)
    clock[0] += 100
    before = files(persistent._root_dir)
    memory = dict(vault.cache)
    passwords = dict(vault._password_set_at)
    cipher = persistent._fernet
    forbid_effects(monkeypatch, vault, persistent)
    assert vault.handle_request({"action": "ping", "health_only": True})["cache_observation"] == describe(
        vault._cache_observation_receiver,
    )
    result = inspect(vault, max_age_seconds=1)
    snapshot = result["snapshot"]
    assert valid_snapshot(snapshot, 1)
    assert snapshot["state"] == "inspected" and snapshot["complete"]
    target = snapshot["targets"][0]
    assert target["state"] == "invalid" and target["pending_rotation"] and target["blocked"]
    assert target["binding_matches"] and target["revocation_matches"] is False
    assert target["fresh"] is False and target["relevant_fences"] == [False, True, False, False]
    assert files(persistent._root_dir) == before
    assert persistent._fernet is cipher and vault.cache == memory and vault._password_set_at == passwords
    serialized = json.dumps(result)
    assert not any(value in serialized for value in ("fixture-value", "fixture-key", "fixture-candidate", kpdb))


@pytest.mark.parametrize("failure", ["missing-lock", "missing-primary", "corrupt", "unreadable", "busy", "changed"])
def test_unqualified_inputs_are_explicit_and_never_repaired(
    observation_service: ServiceFixture, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    vault, persistent, kpdb, _clock = observation_service
    context(monkeypatch, kpdb)
    assert vault.handle_request({"action": "get", "entry": "entry", "group": "Allowed"})["ok"]
    if failure == "missing-lock":
        persistent._lock_file.unlink()
    elif failure == "missing-primary":
        persistent._cache_file.unlink()
    elif failure == "corrupt":
        persistent._cache_file.write_bytes(b"fixture-ciphertext:not-json")
    elif failure == "unreadable":
        def unreadable(**_kw: Any) -> Any:
            raise CacheDecryptionUnavailable("fixture-private-decoder-detail")
        monkeypatch.setattr(persistent, "_read_selected_store", unreadable)
    elif failure == "busy":
        @contextlib.contextmanager
        def busy(*_args: Any, **_kw: Any) -> Any:
            raise TimeoutError("fixture-private-contention")
            yield
        monkeypatch.setattr(persistent, "_file_lock", busy)
    else:
        witness = cache_observation._witness
        calls: list[bool] = []
        def changed(paths: Any) -> Any:
            calls.append(True)
            return witness(paths) if len(calls) == 1 else ["changed"]
        monkeypatch.setattr(cache_observation, "_witness", changed)
    before = files(persistent._root_dir)
    forbid_effects(monkeypatch, vault, persistent)
    result = inspect(vault)["snapshot"]
    assert valid_snapshot(result, 1) and not result["complete"]
    expected = {
        "missing-lock": "missing", "missing-primary": "missing",
        "corrupt": "inspected", "unreadable": "inspected", "busy": "busy", "changed": "changed",
    }
    assert result["state"] == expected[failure]
    if failure in ("corrupt", "unreadable"):
        assert result["primary"]["state"] == ("invalid" if failure == "corrupt" else "unavailable")
        assert result["targets"][0]["state"] == "unknown"
    assert files(persistent._root_dir) == before
    assert "fixture-private-" not in json.dumps(result)


@pytest.mark.parametrize("options", [
    {"expected_receiver": "other"}, {"targets": [["/", "password"]]},
    {"targets": [["entry", False]]}, {"targets": [["entry", "password"]] * 129},
    {"targets": "entry"}, {"kpdb": None}, {"kpdb": []}, {"group": False},
    {"max_age_seconds": True}, {"max_age_seconds": -1},
])
def test_invalid_or_replaced_receiver_refuses_before_protected_read(
    observation_service: ServiceFixture, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any],
) -> None:
    vault, _persistent, _kpdb, _clock = observation_service
    monkeypatch.setattr(service, "get_cache", lambda: pytest.fail("refusal read protected state"))
    monkeypatch.setattr(vault, "_check_password_ttl", lambda: pytest.fail("refusal expired auth"))
    assert inspect(vault, **options)["ok"] is False


def test_missing_crypto_does_not_turn_existing_records_into_confirmed_absence(
    observation_service: ServiceFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, persistent, kpdb, _clock = observation_service
    context(monkeypatch, kpdb)
    assert vault.handle_request({"action": "get", "entry": "entry", "group": "Allowed"})["ok"]
    before = files(persistent._root_dir)
    monkeypatch.setattr(cache_observation, "IS_WINDOWS", False)
    monkeypatch.setattr(persistent, "_crypto_available", lambda: False)
    forbid_effects(monkeypatch, vault, persistent)
    result = inspect(vault)["snapshot"]
    assert valid_snapshot(result, 1) and not result["complete"]
    assert result["primary"]["state"] == "unavailable"
    assert result["targets"][0]["state"] == "unknown"
    assert result["targets"][0]["binding_matches"] is None
    assert result["key"]["state"] == "present"
    assert files(persistent._root_dir) == before


@pytest.mark.parametrize("artifact", ["primary", "key", "epochs", "replica"])
@pytest.mark.parametrize("recovers", [False, True])
def test_unreadable_artifact_retains_independent_metadata_but_not_qualification(
    observation_service: ServiceFixture, monkeypatch: pytest.MonkeyPatch,
    artifact: str, recovers: bool,
) -> None:
    vault, persistent, kpdb, _clock = observation_service
    context(monkeypatch, kpdb)
    assert vault.handle_request({"action": "get", "entry": "entry", "group": "Allowed"})["ok"]
    denied = {
        "primary": persistent._cache_file, "key": persistent._key_file,
        "epochs": persistent._root_dir / service_cache_epochs.FILENAME,
        "replica": persistent._base_dir / cache_machine.DIRECTORY / cache_machine.FILENAME,
    }[artifact]
    original = cache_recovery._bytes
    calls = 0

    def read(path: Path, limit: int) -> Any:
        nonlocal calls
        if path == denied:
            calls += 1
            if not recovers or calls == 1:
                raise PermissionError("fixture-private-artifact")
        return original(path, limit)

    before = files(persistent._root_dir)
    monkeypatch.setattr(cache_recovery, "_bytes", read)
    forbid_effects(monkeypatch, vault, persistent)
    result = inspect(vault)["snapshot"]
    assert valid_snapshot(result, 1) and not result["complete"]
    if recovers:
        assert result["state"] == "changed"
    else:
        assert result["selection"]["identity"] is not None
        assert result["key"]["state"] == ("unavailable" if artifact == "key" else "present")
        assert result["revocations"]["state"] == ("unavailable" if artifact == "epochs" else "missing")
        assert result["primary"]["state"] == ("unavailable" if artifact in {"primary", "key"} else "readable")
        assert result["targets"][0]["state"] == ("valid" if artifact == "replica" else "unknown")
        if artifact == "replica":
            assert result["replica"] == {"state": "unavailable", "matches_primary": None}
    assert files(persistent._root_dir) == before
    assert "fixture-private-artifact" not in json.dumps(result)


@pytest.mark.parametrize("caller_database", [True, False])
@pytest.mark.parametrize("native", [
    False, pytest.param(True, marks=pytest.mark.skipif(os.name == "nt", reason="Unix socket")),
])
def test_parser_and_private_transport_preserve_one_selection_and_skip_expiry(
    observation_service: ServiceFixture, selected: Any, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], caller_database: bool, native: bool,
) -> None:
    vault, persistent, kpdb, clock = observation_service
    repository, _caller, _registry = selected
    write(repository, {"cache_entries": ["entry"]})
    assert vault.handle_request({"action": "get", "entry": "entry", "group": "Allowed"})["ok"]
    before = files(persistent._root_dir)
    clock[0] += 100
    forbid_effects(monkeypatch, vault, persistent)
    discoveries: list[bool] = []

    async def exercise(socket_path: str | None = None) -> None:
        connections = VaultConnections(vault, service.handle_client)
        if sys.platform != "win32" and socket_path is not None:
            listener = await asyncio.start_unix_server(connections.callback("unix"), socket_path)
            endpoint = Endpoint("unix", socket_path, source="fixture")
            port = 0
            monkeypatch.setattr(cli, "_send_tcp", lambda *_a, **_kw: pytest.fail("alternate route"))
            monkeypatch.setattr(vault, "_serving_context", {
                "state": "verified", "context": "unix-user", "primary_at_start": "readable",
            })
        else:
            listener = await asyncio.start_server(connections.callback("tcp"), "127.0.0.1", 0)
            host, port = listener.sockets[0].getsockname()[:2]
            endpoint = Endpoint("tcp", f"{host}:{port}", source="fixture")
            monkeypatch.setattr(cli, "_send_socket", lambda *_a, **_kw: pytest.fail("alternate route"))
        # Receiver recovery identity always comes from its own selected context.
        original_context = config.ResolvedVault(None, kpdb, "Allowed", port, {"port": "fixture"})
        monkeypatch.setattr(config, "resolve_context", lambda **_kw: original_context)
        if not caller_database:
            actual_send = cli.send_command
            def without_database(request: Any, **kwargs: Any) -> Any:
                kwargs["_context"] = config.ResolvedVault(None, None, "Allowed", port, {"port": "fixture"})
                return actual_send(request, **kwargs)
            monkeypatch.setattr(cli, "send_command", without_database)
        def discover(*_args: Any, **_kw: Any) -> Endpoint:
            discoveries.append(True)
            return endpoint
        monkeypatch.setattr(cli, "_discover_endpoint", discover)
        try:
            code = await asyncio.to_thread(cli.main, [
                "--configuration-root", str(repository), "cache-inspect", "--json",
                *(["--require-primary-coverage"] if native else []),
            ])
            assert code == 0
            result = json.loads(capsys.readouterr().out)
            if native:
                assert result == {
                    "state": "confirmed", "receiver": vault._cache_observation_receiver, "covered": 1, "total": 1,
                }
            else:
                assert result["contract"] == CONTRACT and result["snapshot"]["targets"][0]["state"] == "valid"
            assert discoveries == [True]
            assert files(persistent._root_dir) == before
        finally:
            await connections.close([listener], [], lambda: None)
            assert not connections.clients and not connections.workers and not connections.work
    if native:
        # The supervised pytest base can already exceed AF_UNIX's path limit.
        with tempfile.TemporaryDirectory(prefix="vault-test-", dir="/tmp") as directory:
            asyncio.run(exercise(str(Path(directory) / "v.sock")))
    else:
        asyncio.run(exercise())


@pytest.mark.skipif(os.name != "nt", reason="native Windows protection")
@pytest.mark.parametrize("replica", [False, True])
def test_actual_native_protection_and_replica_are_observed_without_writeback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replica: bool,
) -> None:
    root = tmp_path / "cache"
    monkeypatch.setenv("AGENT_VAULT_CACHE_DIR", str(root))
    monkeypatch.setenv("AGENT_VAULT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(config.PINNED_CONTEXT_ENV, raising=False)
    kpdb = str(tmp_path / "synthetic.kdbx")
    context(monkeypatch, kpdb)
    security = cache_machine._security()
    cache_recovery._private_directory(root, security)
    persistent = cache.PersistentCache(root)
    persistent._fernet = DpapiCacheCipher()
    selected_store = ServiceCacheStore(persistent, kpdb, "Allowed")
    assert selected_store.put("entry", "password", "synthetic-native-value", 1) is not None
    if replica:
        cache_machine.prepare(persistent)
    before = files(root)
    snapshot = cache_observation.observe(persistent, kpdb, "Allowed", [("entry", "password")], set(), None)
    assert valid_snapshot(snapshot, 1) and snapshot["complete"]
    assert snapshot["primary"] == {"state": "readable", "protection": "user-dpapi"}
    assert snapshot["replica"]["state"] == ("readable" if replica else "absent")
    assert snapshot["targets"][0]["state"] == "valid"
    assert files(root) == before
    assert "synthetic-native-value" not in json.dumps(snapshot)


@pytest.mark.skipif(os.name != "nt", reason="native Windows protection and recovery ACLs")
@pytest.mark.parametrize("coordinated", [False, True])
def test_selected_recovery_reports_coordination_without_creating_its_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, coordinated: bool,
) -> None:
    root = tmp_path / "cache"
    monkeypatch.setenv("AGENT_VAULT_CACHE_DIR", str(root))
    monkeypatch.setenv("AGENT_VAULT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(config.PINNED_CONTEXT_ENV, raising=False)
    kpdb = str(tmp_path / "synthetic.kdbx")
    context(monkeypatch, kpdb)
    security = cache_machine._security()
    cache_recovery._private_directory(root, security)
    persistent = cache.PersistentCache(root)
    persistent._fernet = DpapiCacheCipher()
    assert ServiceCacheStore(persistent, kpdb, "Allowed").put("entry", "password", "native-value", 1)
    source = cache_recovery.source_key(root)
    parent, compartment, marker = cache_recovery._paths(root, source)
    current = compartment / "current"
    for directory in (parent, compartment, current):
        cache_recovery._private_directory(directory, security)
    write_protected(parent, parent / "active.json", cache_recovery.COORDINATED, security)
    record = {
        "version": 1, "source": source, "created_at": "fixture",
        "original": {"state": "preserved-in-place", "reason": "unselected-source"},
    }
    write_protected(compartment, marker, json.dumps(record).encode(), security)
    write_protected(current, current / "credential-cache.enc", persistent._cache_file.read_bytes(), security)
    write_protected(current, current / "credential-cache.lock", b"", security)
    if coordinated:
        write_protected(compartment, compartment / "coordinated.json", cache_recovery.COORDINATED, security)
    before = files(root)
    result = cache_observation.observe(persistent, kpdb, "Allowed", [("entry", "password")], set(), None)
    assert valid_snapshot(result, 1)
    assert result["selection"] == {
        "identity": source, "recovery": "selected",
        "coordination": "complete" if coordinated else "pending",
    }
    assert result["primary"]["state"] == "readable" and result["targets"][0]["state"] == "valid"
    assert result["complete"] is coordinated
    assert files(root) == before


@pytest.mark.skipif(os.name != "nt", reason="native Windows key envelopes")
@pytest.mark.parametrize("bare", [False, True])
def test_key_envelope_and_near_compaction_ledger_are_never_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bare: bool,
) -> None:
    root = tmp_path / "cache"
    monkeypatch.setenv("AGENT_VAULT_CACHE_DIR", str(root))
    monkeypatch.setenv("AGENT_VAULT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(config.PINNED_CONTEXT_ENV, raising=False)
    kpdb = str(tmp_path / "synthetic.kdbx")
    context(monkeypatch, kpdb)
    persistent = cache.PersistentCache(root)
    assert ServiceCacheStore(persistent, kpdb, "Allowed").put("entry", "password", "legacy-value", 1)
    if bare:
        from agent_vault import kek
        persistent._key_file.write_bytes(kek.unwrap_bytes(persistent._key_file.read_bytes()))
    ledger = root / service_cache_epochs.FILENAME
    payload = json.dumps({
        "version": 1, "epochs": {"unrelated:" + "x" * (service_cache_epochs.MAX_BYTES - 128): "1" * 32},
    }, separators=(",", ":")).encode()
    assert service_cache_epochs.MAX_BYTES - 128 < len(payload) < service_cache_epochs.MAX_BYTES
    ledger.write_bytes(payload)
    before = files(root)
    result = cache_observation.observe(persistent, kpdb, "Allowed", [("entry", "password")], set(), None)
    assert valid_snapshot(result, 1) and result["complete"]
    assert result["key"]["envelope"] == ("bare" if bare else "dpapi")
    assert result["key"]["rewrap_on_write"] is bare
    assert result["revocations"]["bytes"] == len(payload) and result["revocations"]["fence_count"] == 1
    assert result["targets"][0]["state"] == "valid"
    assert files(root) == before
    assert len(json.dumps(result)) < 4096
