"""The cooperative opt-in never falls through to reader or writer replacement."""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from agent_procutil._daemon_instance_identity import path_identity
from zdd.private_protocol import PeerIdentity

from agent_vault import (
    config,
    launch,
    service,
    service_generation,
    service_predecessor,
    serving_context,
)
from agent_vault import service_cooperative_readiness as readiness
from agent_vault.rendezvous import Endpoint, read_endpoint_strict
from agent_vault.service_handoff import peer_identity


@pytest.fixture
def selected_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[Path, Path, dict[str, str], dict[str, Any]]:
    tmp_path = tmp_path.resolve()
    slot = tmp_path / "versions" / "selected"
    marker = slot / ".runtime-bootstrap" / "runtime-generation"
    marker.parent.mkdir(parents=True)
    identity = "1" * 32
    marker.write_text(identity, encoding="ascii")
    (tmp_path / "current-version").write_text(slot.name, encoding="ascii")
    source = slot / "agent_vault" / "service.py"
    source.parent.mkdir()
    source.touch()
    endpoint = tmp_path / "endpoint.json"
    windows = os.name == "nt"
    transport, address = (
        ("pipe", r"\\.\pipe\vault-readiness-fixture") if windows
        else ("unix", str(tmp_path / "vault.sock"))
    )
    endpoint.write_text(
        json.dumps(Endpoint(transport, address, 4321, installation_id="fixture").to_record()),
        encoding="ascii",
    )
    device, inode = path_identity(tmp_path)
    record = {
        "instance_id": "fixture",
        "pid": "4321",
        "birth": "fixture-birth",
        "service": "agent-vault",
        "state": "running",
        "purpose": "production",
        "lifecycle": "resident",
        "protected": "0",
        "source": str(source),
        "runtime_root": str(tmp_path),
        "runtime_device": device,
        "runtime_inode": inode,
    }
    peer = PeerIdentity(4321, "91", "fixture-owner")
    response: dict[str, Any] = {
        "ok": True,
        "pid": peer.pid,
        "runtime_generation": identity,
        "generation_protocol": 1,
        "cooperative_readiness_protocol": 1,
        "auth_handoff_versions": [1],
        "accepting_work": True,
        "serving_context": {
            "state": "verified",
            "context": "windows-interactive" if windows else "unix-user",
            "primary_at_start": "readable",
        },
    }
    monkeypatch.setattr(config, "IS_WINDOWS", windows)
    monkeypatch.setattr(config, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(service_generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(service_generation, "PROCESS_SLOT", slot)
    monkeypatch.setattr(service_generation, "PROCESS_GENERATION", identity)
    monkeypatch.setenv(config.INSTALLATION_ID_ENV, "fixture")
    published = read_endpoint_strict(tmp_path)
    assert published is not None
    (tmp_path / "cooperative-readiness.json").write_text(
        json.dumps(readiness._capability(published, readiness._slot_evidence(), record["birth"])),
        encoding="ascii",
    )

    monkeypatch.setattr(
        service_predecessor, "inspect_instances", lambda *_: [dict(record)] if record else []
    )
    monkeypatch.setattr(service_predecessor, "peer_identity", lambda _pid: peer)
    monkeypatch.setattr(service_predecessor, "identity_state", lambda *_: "matching")
    monkeypatch.setattr(readiness, "peer_identity", lambda _pid: peer)
    monkeypatch.setattr(readiness, "birth_identity", lambda _pid: record["birth"])
    monkeypatch.setattr(readiness, "_probe", lambda *_: response)

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        pytest.fail("cooperative readiness attempted a lifecycle or ordinary command effect")

    for module, functions in (
        (launch, ("request_interactive_owner", "spawn_service")),
        (service, ("_run_resident", "send_command", "write_endpoint", "clear_endpoint")),
        (service_generation, ("generation_running", "ensure_selected")),
        (service_predecessor.Predecessor, ("retire",)),
    ):
        for name in functions:
            monkeypatch.setattr(module, name, forbidden)
    return endpoint, marker, record, response


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("ready", None),
        ("missing", "owner_evidence_unavailable"),
        ("stale_marker", "owner_evidence_unavailable"),
        ("foreign", "owner_evidence_unavailable"),
        ("missing_record", "owner_evidence_unavailable"),
        ("other_slot", "cooperative_prepublication_unavailable"),
        ("legacy_no_capability", "cooperative_capability_unproved"),
        ("stale_capability", "cooperative_capability_unproved"),
        ("timeout", "cooperative_readiness_unproved"),
        ("legacy", "cooperative_readiness_unproved"),
        ("incompatible", "cooperative_readiness_unproved"),
        ("refused", "cooperative_readiness_unproved"),
        ("cache_unreadable", "cache_context_unproved"),
        ("cache_disabled", "cache_context_unproved"),
        ("reselected", "owner_evidence_changed"),
    ],
)
def test_opt_in_checks_only_the_existing_selected_owner(
    case: str,
    code: str | None,
    selected_owner: tuple[Path, Path, dict[str, str], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoint, marker, record, response = selected_owner
    if case == "missing":
        endpoint.unlink()
    elif case == "stale_marker":
        marker.write_text("2" * 32, encoding="ascii")
    elif case == "foreign":
        endpoint.write_text(endpoint.read_text().replace("fixture", "foreign"), encoding="ascii")
    elif case == "missing_record":
        record.clear()
    elif case == "other_slot":
        other = marker.parents[2] / "old" / "agent_vault" / "service.py"
        other.parent.mkdir(parents=True)
        other.touch()
        record["source"] = str(other)
        monkeypatch.setattr(
            readiness, "_probe", lambda *_: pytest.fail("contacted a displaced generation"),
        )
    elif case in ("legacy_no_capability", "stale_capability"):
        capability = endpoint.with_name("cooperative-readiness.json")
        if case == "legacy_no_capability":
            capability.unlink()
        else:
            capability.write_text(capability.read_text().replace("fixture-birth", "older-birth"))
        legacy = service.VaultService()
        activity = legacy.last_activity

        def probe_legacy(*_args: object) -> dict[str, Any]:
            return legacy._dispatch_request(
                {"action": "ping", "health_only": True}, "fixture", "unix",
            )

        monkeypatch.setattr(readiness, "_probe", probe_legacy)
    elif case == "timeout":
        monkeypatch.setattr(readiness, "_probe", lambda *_: None)
    elif case == "legacy":
        del response["cooperative_readiness_protocol"]
    elif case == "incompatible":
        response["auth_handoff_versions"] = [999]
    elif case == "refused":
        response["accepting_work"] = False
    elif case == "cache_unreadable":
        response["serving_context"]["primary_at_start"] = "unreadable"
    elif case == "cache_disabled":
        response["serving_context"]["primary_at_start"] = "disabled"
    elif case == "reselected":
        original = readiness._slot_evidence()
        evidence = iter([original, ("2" * 32, original[1])])
        monkeypatch.setattr(readiness, "_slot_evidence", lambda: next(evidence))
    before = endpoint.read_bytes() if endpoint.exists() else None
    monkeypatch.setattr(
        sys, "argv", ["service", "--foreground", "--persistent", "--cooperative-only"]
    )
    with pytest.raises(SystemExit) as result:
        service.main()
    assert result.value.code == (0 if code is None else 1)
    if code is None:
        assert "no transition performed" in capsys.readouterr().out
    else:
        assert f"({code})" in capsys.readouterr().err
    assert (endpoint.read_bytes() if endpoint.exists() else None) == before
    if case in ("legacy_no_capability", "stale_capability"):
        assert legacy.last_activity == activity


@pytest.mark.parametrize(
    "argument", ["--stop", "--export-handoff", "--handoff-stdin", "--ensure-selected"],
)
def test_cooperative_opt_in_refuses_conflicting_actions(
    monkeypatch: pytest.MonkeyPatch, argument: str,
) -> None:
    monkeypatch.setattr(sys, "argv", ["service", "--cooperative-only", argument])
    with pytest.raises(SystemExit) as result:
        service.main()
    assert result.value.code == 2


def test_cooperative_inspection_does_not_require_caller_activation(
    monkeypatch: pytest.MonkeyPatch,
    selected_owner: tuple[Path, Path, dict[str, str], dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_vault import service_arguments

    endpoint, _marker, _record, _response = selected_owner
    monkeypatch.setattr(service_arguments, "runtime_enabled", lambda: False)
    # Restore this process-local binding when the fixture ends.
    from agent_vault import configuration_scope

    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", "")
    arguments = ["service", "--foreground", "--configuration-root", str(endpoint.parent)]
    monkeypatch.setattr(sys, "argv", [*arguments, "--cooperative-only"])
    with pytest.raises(SystemExit) as inspected:
        service.main()
    assert inspected.value.code == 0
    assert "no transition performed" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", arguments)
    with pytest.raises(SystemExit) as ordinary_launch:
        service.main()
    assert ordinary_launch.value.code == 2
    assert "activation requires enabled=true" in capsys.readouterr().err


def test_capability_publication_cannot_certify_another_resident(
    selected_owner: tuple[Path, Path, dict[str, str], dict[str, Any]],
) -> None:
    endpoint, _marker, record, _response = selected_owner
    capability = endpoint.with_name("cooperative-readiness.json")
    capability.unlink()
    readiness.publish_capability(endpoint.parent)
    assert not capability.exists()

    published = read_endpoint_strict(endpoint.parent)
    assert published is not None
    ours = Endpoint(published.transport, published.address, os.getpid(), installation_id="fixture")
    endpoint.write_text(json.dumps(ours.to_record()), encoding="ascii")
    readiness.publish_capability(endpoint.parent)
    assert json.loads(capability.read_text()) == readiness._capability(
        ours, readiness._slot_evidence(), record["birth"],
    )


def test_readiness_ping_is_native_only_and_never_enters_regular_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", False)
    vault = service.VaultService()
    monkeypatch.setattr(
        vault, "_dispatch_request", lambda *_: pytest.fail("entered ordinary request")
    )
    proof = {"state": "verified", "context": "unix-user", "primary_at_start": "empty"}
    observed: list[bool] = []

    def verify() -> dict[str, str]:
        observed.append(True)
        return proof

    monkeypatch.setattr(serving_context, "verify", verify)
    request = {"action": "ping", "health_only": True, "cooperative_readiness": True}
    assert vault.handle_request(request, transport="tcp") == {"ok": False}
    assert observed == []
    response = vault.handle_request(request, transport="unix")
    assert response["cooperative_readiness_protocol"] == 1
    assert response["serving_context"] == proof
    assert observed == [True]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux authenticated local socket")
def test_native_probe_rejects_wrong_birth_before_sending(hermetic_vault_ipc: Path) -> None:
    endpoint = Endpoint("unix", str(hermetic_vault_ipc / "cooperative.sock"), os.getpid())
    peer = peer_identity(os.getpid())
    wrong = PeerIdentity(peer.pid, str(int(peer.start_time) + 1), peer.principal)
    messages: list[bytes] = []
    with socket.socket(getattr(socket, "AF_UNIX")) as listener:
        listener.bind(endpoint.address)
        listener.listen(2)
        listener.settimeout(3)

        def receive() -> None:
            for _ in range(2):
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(3)
                    data = connection.recv(4096)
                    messages.append(data)
                    if data:
                        connection.sendall(b'{"ok":true}\n')

        worker = Thread(target=receive)
        worker.start()
        try:
            with pytest.raises(RuntimeError, match="identity"):
                readiness._probe(endpoint, wrong)
            assert readiness._probe(endpoint, peer) == {"ok": True}
        finally:
            worker.join(4)
        assert not worker.is_alive()
    assert messages[0] == b""
    assert json.loads(messages[1]) == {
        "action": "ping",
        "health_only": True,
        "cooperative_readiness": True,
    }
