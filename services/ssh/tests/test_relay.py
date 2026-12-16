import asyncio
import json

import pytest
from pathlib import Path
from typing import TYPE_CHECKING

from agent_ssh_service.config import Document, ServiceConfig, SSHServiceError, canonical, decode
from agent_ssh_service.gateway import SSHService
from agent_ssh_service.hosting import registered_lifetime
from agent_ssh_service.relay import (
    NativeRelay,
    _legacy_native_config,
    authorization,
    native_config,
    verify_host_pin,
)
from agent_ssh_service.store import DirectoryStore

if TYPE_CHECKING:
    from services.ssh.tests.conftest import enrollment, key
    from services.ssh.tests.test_notifications import request
else:
    from conftest import enrollment, key
    from test_notifications import request


def relay_document(config: ServiceConfig) -> Document:
    value = config.to_dict()
    root = value["data_dir"]
    from pathlib import Path

    value["relay"] = {
        "sshd": str(Path(root) / "sshd"),
        "ssh_keygen": str(Path(root) / "ssh-keygen"),
        "host_key_file": str(Path(root) / "host-key"),
        "host_public_key": key(50), "listen_host": "127.0.0.1",
        "port": 22222, "user": "owner",
    }
    return value


def join(index: int = 0) -> Document:
    return {**enrollment(index), "relay_public_key": key(30 + index)}


@pytest.mark.parametrize("comment", ["", " owner@disposable", " comment with spaces"])
def test_derived_host_pin_compares_identity_not_openssh_comment(comment: str) -> None:
    verify_host_pin(key(50) + comment + "\n", key(50))


@pytest.mark.parametrize("derived", [
    "", "comment only", key(51), key(50).replace("ssh-ed25519", "ssh-rsa"),
    key(50) + "\n" + key(51), key(50) + "\ncomment",
])
def test_derived_host_pin_refuses_wrong_identity_or_multiple_lines(derived: str) -> None:
    with pytest.raises(SSHServiceError, match="native-relay-host-pin-mismatch"):
        verify_host_pin(derived, key(50))


def test_native_projection_is_forward_only_and_separates_peer_key_roles(config: ServiceConfig, tmp_path: Path) -> None:
    selected = ServiceConfig.from_dict(relay_document(config))
    store = DirectoryStore(selected)
    store.enroll("principal-worker-a", join())
    store.enroll("principal-worker-b", join(1))
    compiled = authorization(store.relay_snapshot()).decode()
    assert key(1) not in compiled and key(2) not in compiled
    lines = compiled.splitlines()
    assert len(lines) == 2
    assert all(line.count("permitlisten=") == 1 for line in lines)
    assert all(line.count("permitopen=") == 2 for line in lines)
    assert 'permitlisten="127.0.0.1:24001"' in lines[0]
    assert 'permitlisten="127.0.0.1:24002"' not in lines[0]
    assert "restrict,port-forwarding," in lines[0]
    content = native_config(selected.to_dict()["relay"], tmp_path).decode()
    for expected in (
        "MaxSessions 0", "PermitTTY no", "GatewayPorts no",
        "PermitListen 127.0.0.1:*", "PermitOpen 127.0.0.1:*",
        "AllowStreamLocalForwarding no", "AllowAgentForwarding no", "UsePAM no",
    ):
        assert expected + "\n" in content
    assert "Include " not in content and "Subsystem " not in content


@pytest.mark.parametrize("mutation", [
    "login-key", "another-login-key", "another-relay-key", "missing", "rotation",
])
def test_invalid_relay_enrollment_rolls_back_the_original_journal(config: ServiceConfig, mutation: str) -> None:
    store = DirectoryStore(ServiceConfig.from_dict(relay_document(config)))
    store.enroll("principal-worker-a", join())
    selected = join(1)
    if mutation == "login-key":
        selected["relay_public_key"] = selected["public_key"]
    elif mutation == "another-login-key":
        selected["relay_public_key"] = key(1)
    elif mutation == "another-relay-key":
        selected["relay_public_key"] = key(30)
    elif mutation == "missing":
        selected.pop("relay_public_key")
    else:
        selected = {**join(), "request_id": "changed-relay", "relay_public_key": key(41)}
    before = store.snapshot(), store.relay_snapshot()
    with pytest.raises(SSHServiceError):
        store.enroll("principal-worker-a" if mutation == "rotation" else "principal-worker-b",
                     selected)
    assert (store.snapshot(), store.relay_snapshot()) == before


def test_target_key_cannot_alias_an_existing_relay_key(config: ServiceConfig) -> None:
    store = DirectoryStore(ServiceConfig.from_dict(relay_document(config)))
    store.enroll("principal-worker-a", join())
    with pytest.raises(SSHServiceError, match="distinct"):
        store.enroll("principal-worker-b", {**join(1), "public_key": key(30)})
    assert len(store.relay_snapshot()) == 1


def test_generation_change_removes_old_relay_key_without_rotating_on_retry(config: ServiceConfig) -> None:
    value = relay_document(config)
    selected = ServiceConfig.from_dict(value)
    store = DirectoryStore(selected)
    store.enroll("principal-worker-a", join())
    value["revision"] = 2
    value["bindings"][0]["generation"] = 2
    replacement = DirectoryStore(ServiceConfig.from_dict(value))
    assert replacement.relay_snapshot() == []
    replacement.enroll("principal-worker-a", {
        **join(), "generation": 2, "request_id": "generation-two", "relay_public_key": key(45),
    })
    assert replacement.relay_snapshot()[0]["relay_public_key"] == key(45)
    assert DirectoryStore(ServiceConfig.from_dict(value)).relay_snapshot() == replacement.relay_snapshot()


def test_directional_and_client_only_bindings_emit_non_widening_authorization(
    config: ServiceConfig,
) -> None:
    value = relay_document(config)
    value["policy"]["machines"][0].update(role="client-only", inbound=False, outbound=True)
    value["bindings"][0]["reverse_port"] = None
    value["policy"]["machines"][1].update(inbound=True, outbound=False)
    store = DirectoryStore(ServiceConfig.from_dict(value))

    client_join = {**join(0), "host_key": None}
    store.enroll("principal-worker-a", client_join)
    only_client = authorization(store.relay_snapshot()).decode().splitlines()
    assert only_client == [f'restrict,command="/bin/false" {key(30)}']

    store.enroll("principal-worker-b", join(1))
    lines = authorization(store.relay_snapshot()).decode().splitlines()
    assert lines == [
        'restrict,port-forwarding,command="/bin/false",'
        'permitlisten="deny.invalid:1",'
        f'permitopen="127.0.0.1:24002" {key(30)}',
        'restrict,port-forwarding,command="/bin/false",'
        'permitlisten="127.0.0.1:24002",'
        f'permitopen="deny.invalid:1" {key(31)}',
    ]
    compiled = "\n".join(lines)
    assert key(1) not in compiled and key(2) not in compiled


def test_outbound_only_binding_with_reverse_port_never_exposes_listen_or_target(
    config: ServiceConfig,
) -> None:
    value = relay_document(config)
    value["policy"]["machines"][0].update(inbound=False, outbound=True)
    store = DirectoryStore(ServiceConfig.from_dict(value))
    store.enroll("principal-worker-a", join(0))
    store.enroll("principal-worker-b", join(1))
    lines = authorization(store.relay_snapshot()).decode().splitlines()
    assert lines == [
        'restrict,port-forwarding,command="/bin/false",'
        'permitlisten="deny.invalid:1",'
        f'permitopen="127.0.0.1:24002" {key(30)}',
        'restrict,port-forwarding,command="/bin/false",'
        'permitlisten="127.0.0.1:24002",'
        f'permitopen="127.0.0.1:24002" {key(31)}',
    ]


def test_inbound_only_binding_still_requires_reverse_port(config: ServiceConfig) -> None:
    value = relay_document(config)
    value["policy"]["machines"][0].update(inbound=True, outbound=False)
    value["bindings"][0]["reverse_port"] = None
    with pytest.raises(SSHServiceError, match="inbound-reverse-port-required"):
        ServiceConfig.from_dict(value)
    with pytest.raises(SSHServiceError, match="inbound-reverse-port-required"):
        authorization([{
            "effective_inbound": True, "effective_outbound": False,
            "reverse_port": None, "relay_public_key": key(30),
        }])


def test_authorization_omits_port_forwarding_when_both_directions_disabled() -> None:
    lines = authorization([{
        "effective_inbound": False, "effective_outbound": False,
        "reverse_port": None, "relay_public_key": key(30),
    }]).decode().splitlines()
    assert lines == [f'restrict,command="/bin/false" {key(30)}']


def test_prepare_migrates_exact_legacy_sshd_config_and_rejects_unrelated_edits(
    config: ServiceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys
    import agent_ssh_service.relay as relay_mod
    import agent_procutil.owned_process as owned_mod
    from types import SimpleNamespace

    selected = ServiceConfig.from_dict(relay_document(config))
    store = DirectoryStore(selected)
    store.enroll("principal-worker-a", join(0))
    relay_spec = selected.to_dict()["relay"]
    host_key = Path(relay_spec["host_key_file"])
    host_key.write_text("fixture-key", encoding="ascii")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setitem(
        sys.modules,
        "pwd",
        SimpleNamespace(getpwuid=lambda _uid: SimpleNamespace(pw_name="owner", pw_dir="/tmp")),
    )
    monkeypatch.setattr(relay_mod, "private", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        relay_mod,
        "write",
        lambda path, content: Path(path).write_bytes(content),
    )

    def fake_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        if argv[0] == relay_spec["ssh_keygen"]:
            return SimpleNamespace(returncode=0, stdout=relay_spec["host_public_key"] + "\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(owned_mod, "run_caller_owned", fake_run)

    # Simulate an existing bidirectional deployment upgraded from prior generated artifacts.
    relay = NativeRelay(store)
    relay.root.mkdir(mode=0o700, exist_ok=True)
    owner = canonical({
        "schema": "agent-ssh.native-relay", "version": 1,
        **{name: store.config.authority[name] for name in (
            "fleet", "gateway", "slot", "controller",
        )}, "relay": relay_spec,
    })
    (relay.root / "owner.json").write_bytes(owner)
    legacy = _legacy_native_config(relay_spec, relay.root)
    assert b"PermitListen 127.0.0.1:*" not in legacy
    (relay.root / "sshd_config").write_bytes(legacy)

    relay.prepare()
    migrated = (relay.root / "sshd_config").read_bytes()
    assert migrated == native_config(relay_spec, relay.root)
    assert b"PermitListen 127.0.0.1:*\nPermitOpen 127.0.0.1:*\n" in migrated

    # Unrelated hand edits must still be refused as drift.
    (relay.root / "sshd_config").write_bytes(legacy + b"# hand-edit\n")
    with pytest.raises(SSHServiceError, match="native-relay-config-drift"):
        relay.prepare()


def test_native_policy_cannot_change_under_the_same_config_revision(config: ServiceConfig) -> None:
    value = relay_document(config)
    DirectoryStore(ServiceConfig.from_dict(value))
    value["relay"]["host_public_key"] = key(51)
    with pytest.raises(SSHServiceError, match="configuration-revision-conflict"):
        DirectoryStore(ServiceConfig.from_dict(value))


def test_enabling_relay_does_not_adopt_legacy_enrollment_without_a_new_generation(config: ServiceConfig) -> None:
    store = DirectoryStore(config)
    before, _ = store.enroll("principal-worker-a", enrollment())
    value = relay_document(config)
    value["revision"] = 2
    with pytest.raises(SSHServiceError, match="relay-public-key-required"):
        DirectoryStore(ServiceConfig.from_dict(value))
    assert store.snapshot() == before


async def test_committed_join_retries_native_convergence_under_the_same_request(config: ServiceConfig) -> None:
    store = DirectoryStore(ServiceConfig.from_dict(relay_document(config)))
    calls: list[list[Document]] = []

    def reconcile() -> None:
        calls.append(store.relay_snapshot())
        if len(calls) == 1:
            raise OSError("synthetic local writer failure")

    service = SSHService(store, reconcile_relay=reconcile)
    selected = request("principal-worker-a", "POST", "/enroll", canonical(join()))
    first = await service.handle(selected)
    assert first.status == 503 and decode(first.body)["error"] == "native-relay-unavailable"
    assert store.snapshot()["directory"]["revision"] == 2
    second = await service.handle(selected)
    assert second.status == 200 and decode(second.body)["directory"]["revision"] == 2
    assert calls[0] == calls[1]
    # Public notifications retain the existing shape; relay keys are not login keys.
    assert "relay_public_key" not in json.dumps(decode(second.body))


async def test_registration_waits_for_native_custody_and_drains_both_lifetimes() -> None:
    stop, native_ready, registered, drained = (
        asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event(),
    )

    class Relay:
        async def run(self, selected_stop: asyncio.Event, ready: asyncio.Event) -> None:
            await native_ready.wait()
            ready.set()
            await selected_stop.wait()
            await asyncio.sleep(0.01)
            drained.set()

    class Connector:
        async def run(self, selected_stop: asyncio.Event) -> None:
            assert native_ready.is_set()
            registered.set()
            await selected_stop.wait()

    owner = asyncio.create_task(registered_lifetime(Connector(), Relay(), stop))
    try:
        await asyncio.sleep(0.01)
        assert not registered.is_set()
        native_ready.set()
        await asyncio.wait_for(registered.wait(), 1)
        stop.set()
        await asyncio.wait_for(owner, 1)
        assert drained.is_set()
    finally:
        native_ready.set()
        stop.set()
        await asyncio.gather(owner, return_exceptions=True)


async def test_native_failure_withdraws_the_existing_gateway_channel() -> None:
    stop, registered, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Relay:
        async def run(self, selected_stop: asyncio.Event, ready: asyncio.Event) -> None:
            ready.set()
            await registered.wait()
            raise SSHServiceError("synthetic-native-exit")

    class Connector:
        async def run(self, selected_stop: asyncio.Event) -> None:
            registered.set()
            await selected_stop.wait()
            drained.set()

    with pytest.raises(SSHServiceError, match="synthetic-native-exit"):
        await asyncio.wait_for(registered_lifetime(Connector(), Relay(), stop), 1)
    assert drained.is_set()
