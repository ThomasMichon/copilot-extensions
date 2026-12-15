"""Unit and acceptance tests for Gateway SSH member profiles, ``via``, and supervisor (#15514)."""

from __future__ import annotations

import base64
import struct
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.gateway_ssh import (
    WINDOWS_WAKE_EVENT_ID,
    WINDOWS_WAKE_PROVIDER,
    ChildScopedRelaySupervisor,
    Refused,
    ReverseConnectorSpec,
    build_reverse_connector_argv,
    check_member_status,
    converge_member_profiles,
    default_known_hosts_path,
    parse_member_topology,
    render_windows_wake_autostart_plan,
    to_driver_result,
)


def _ed25519(seed_byte: int) -> str:
    body = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes([seed_byte]) * 32
    return "ssh-ed25519 " + base64.b64encode(body).decode("ascii")


def _build_eight_member_registry(
    *, include_ninth: bool = False, include_via_container: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    machines: dict[str, Any] = {
        "gw-host": {"hostname": "gw-host", "environment": "linux"},
    }
    members: list[str] = []
    dir_rows: list[dict[str, Any]] = []
    count = 9 if include_ninth else 8
    for idx in range(1, count + 1):
        name = f"member-{idx}"
        port = 24200 + idx
        hkey = _ed25519(30 + idx)
        machines[name] = {
            "hostname": name,
            "environment": "windows" if idx <= 6 else "linux",
            "ssh": {
                "gateway": {
                    "user": f"user{idx}",
                    "reverse_port": port,
                    "inbound": True,
                    "outbound": True,
                    "host_key": hkey,
                }
            },
        }
        members.append(name)
        dir_rows.append(
            {
                "machine": name,
                "reverse_port": port,
                "host_key": hkey,
            }
        )
    if include_via_container:
        machines["dev-container"] = {
            "hostname": "dev-container.internal",
            "environment": "linux",
            "ssh": {
                "gateway": {
                    "user": "vscode",
                    "via": "member-2",
                    "target_host": "127.0.0.1",
                    "target_port": 2222,
                    "inbound": True,
                    "outbound": False,
                    "host_key": _ed25519(90),
                }
            },
        }
        members.append("dev-container")

    doc = {
        "machines": machines,
        "ssh_domains": {
            "fleet-mesh": {
                "controller": "gw-host",
                "members": members,
            }
        },
    }
    directory = {
        "schema": "fleet-manager.gateway-ssh-directory",
        "version": 1,
        "machines": dir_rows,
    }
    return doc, directory


def test_eight_declared_members_emit_all_profiles_and_honest_status_catches_missing_or_late_peer(
    tmp_path: Path,
) -> None:
    doc, directory = _build_eight_member_registry()
    config_d = tmp_path / "ssh" / "config.d"
    identity = tmp_path / "id_ed25519"
    identity.write_text("stub", encoding="utf-8")

    # Unrelated user profile must survive every convergence retry.
    config_d.mkdir(parents=True)
    unrelated = config_d / "99-personal.conf"
    unrelated.write_text("Host personal-box\n    HostName 10.0.0.5\n", encoding="utf-8")

    topology = parse_member_topology(doc, "fleet-mesh", "member-1")

    # Before setup, status MUST NOT report ready.
    before = check_member_status(
        topology,
        directory,
        config_d=config_d,
        gateway_alias="gw-host",
        identity_file=identity,
        supervisor_healthy=True,
    )
    assert before["state"] == "planned"
    assert len(before["missing_aliases"]) == 7

    # Setup emits a profile for every declared peer (7 peers for member-1) and stores pins OUTSIDE config.d/.
    converged = converge_member_profiles(
        topology, directory, config_d=config_d, gateway_alias="gw-host", identity_file=identity,
    )
    assert len(converged["emitted_aliases"]) == 7
    assert converged["unenrolled_peers"] == []
    kh_path = Path(converged["known_hosts_path"])
    assert kh_path == default_known_hosts_path(config_d, "fleet-mesh")
    assert kh_path.parent != config_d.resolve()
    root_ssh_cfg = config_d.parent / "config"
    assert root_ssh_cfg.is_file()
    assert "Include config.d/*" in root_ssh_cfg.read_text(encoding="utf-8")

    # Unobserved supervisor (default supervisor_healthy=False) must NOT claim ready.
    unobserved = check_member_status(
        topology, directory, config_d=config_d, gateway_alias="gw-host", identity_file=identity,
    )
    assert unobserved["state"] == "planned"

    ready = check_member_status(
        topology,
        directory,
        config_d=config_d,
        gateway_alias="gw-host",
        identity_file=identity,
        supervisor_healthy=True,
    )
    assert ready["state"] == "ready"
    wire = to_driver_result(ready)
    assert set(wire) == {"schema", "version", "state", "detail", "auth_requests"}
    assert wire["schema"] == "agent-ssh.driver-result"
    assert unrelated.read_text(encoding="utf-8") == "Host personal-box\n    HostName 10.0.0.5\n"

    # Deleting known_hosts must cause status to report planned (not ready).
    kh_path.unlink()
    missing_kh = check_member_status(
        topology,
        directory,
        config_d=config_d,
        gateway_alias="gw-host",
        identity_file=identity,
        supervisor_healthy=True,
    )
    assert missing_kh["state"] == "planned"
    assert missing_kh["missing_pins"] is True

    # Late-added 9th member causes honest status to report drift until re-converged.
    doc9, dir9 = _build_eight_member_registry(include_ninth=True)
    topo9 = parse_member_topology(doc9, "fleet-mesh", "member-1")
    drifted = check_member_status(
        topo9,
        dir9,
        config_d=config_d,
        gateway_alias="gw-host",
        identity_file=identity,
        supervisor_healthy=True,
    )
    assert drifted["state"] == "planned"
    assert drifted["missing_aliases"] == ["member-9"]

    converge_member_profiles(
        topo9, dir9, config_d=config_d, gateway_alias="gw-host", identity_file=identity,
    )
    ready9 = check_member_status(
        topo9,
        dir9,
        config_d=config_d,
        gateway_alias="gw-host",
        identity_file=identity,
        supervisor_healthy=True,
    )
    assert ready9["state"] == "ready"


def test_declared_via_emits_proxyjump_direct_on_mediator_and_preserves_pins(tmp_path: Path) -> None:
    doc, directory = _build_eight_member_registry(include_via_container=True)
    config_d = tmp_path / "ssh" / "config.d"
    identity = tmp_path / "id_ed25519"
    identity.write_text("stub", encoding="utf-8")

    topology = parse_member_topology(doc, "fleet-mesh", "member-1")
    converged = converge_member_profiles(
        topology, directory, config_d=config_d, gateway_alias="gw-host", identity_file=identity,
    )
    frag_text = Path(converged["fragment_path"]).read_text(encoding="utf-8")
    assert "Host dev-container\n" in frag_text
    assert "    ProxyJump member-2\n" in frag_text
    assert "    Port 2222\n" in frag_text

    # From member-2 (the mediator itself), dev-container connects directly with NO self ProxyJump.
    mediator_topo = parse_member_topology(doc, "fleet-mesh", "member-2")
    med_conv = converge_member_profiles(
        mediator_topo,
        directory,
        config_d=tmp_path / "med" / "config.d",
        gateway_alias="gw-host",
        identity_file=identity,
    )
    med_frag = Path(med_conv["fragment_path"]).read_text(encoding="utf-8")
    assert "Host dev-container\n" in med_frag
    assert "ProxyJump member-2" not in med_frag

    # Mutate directory host key for member-2: accepted pin must survive retries and surface drift.
    drifted_dir = {
        "schema": "fleet-manager.gateway-ssh-directory",
        "version": 1,
        "machines": [
            {**row, "host_key": _ed25519(99)} if row["machine"] == "member-2" else row
            for row in directory["machines"]
        ],
    }
    status = check_member_status(
        topology,
        drifted_dir,
        config_d=config_d,
        gateway_alias="gw-host",
        identity_file=identity,
        supervisor_healthy=True,
    )
    assert status["state"] == "planned"
    assert "host key drift" in status["detail"]

    kh_text = Path(converged["known_hosts_path"]).read_text(encoding="utf-8")
    assert f"member-2 {_ed25519(32)}" in kh_text


def test_authorized_but_unenrolled_peer_is_reported_and_not_ready(tmp_path: Path) -> None:
    doc, directory = _build_eight_member_registry()
    partial_dir = {
        "schema": "fleet-manager.gateway-ssh-directory",
        "version": 1,
        "machines": [row for row in directory["machines"] if row["machine"] != "member-8"],
    }
    topology = parse_member_topology(doc, "fleet-mesh", "member-1")
    status = check_member_status(
        topology,
        partial_dir,
        config_d=tmp_path / "ssh" / "config.d",
        gateway_alias="gw-host",
        identity_file=tmp_path / "id_ed25519",
        supervisor_healthy=True,
    )
    assert status["state"] == "planned"
    assert status["unenrolled_peers"] == ["member-8"]


def test_supervisor_restarts_only_owned_child_and_emits_windows_wake_trigger(tmp_path: Path) -> None:
    spec = ReverseConnectorSpec(
        gateway_alias="gw-host",
        reverse_port=24201,
        local_sshd_port=2222,
        identity_file=tmp_path / "id_ed25519",
        control_path=tmp_path / "cm-gw",
    )
    argv = build_reverse_connector_argv(spec)
    assert "-N" in argv and "-T" in argv
    assert "ControlMaster=auto" in argv
    assert "ExitOnForwardFailure=yes" in argv
    assert "127.0.0.1:24201:127.0.0.1:2222" in argv

    terminated: list[int] = []
    next_pid = iter([5001, 5002])

    class _FakeChild:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            terminated.append(self.pid)
            self._rc = 0

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return 0 if self._rc is None else self._rc

    unrelated_pid = 9999
    sup = ChildScopedRelaySupervisor(argv, spawner=lambda _a: _FakeChild(next(next_pid)))
    first = sup.ensure_running()
    assert first["ok"] is True and first["pid"] == 5001
    restarted = sup.restart_owned_child()
    assert restarted["ok"] is True
    assert restarted["stopped_pid"] == 5001
    assert restarted["pid"] == 5002
    assert terminated == [5001]
    assert unrelated_pid not in terminated

    wake_plan = render_windows_wake_autostart_plan(
        task_name="fleet-gateway-member-relay",
        executable="fleet-manager.exe",
        arguments=["serve", "--role", "ssh-client"],
        working_directory=tmp_path,
    )
    assert wake_plan["execute"] == "conhost.exe"
    assert wake_plan["headless"] is True
    wake_triggers = [t for t in wake_plan["triggers"] if t["kind"] == "event"]
    assert len(wake_triggers) == 1
    assert wake_triggers[0]["provider"] == WINDOWS_WAKE_PROVIDER
    assert wake_triggers[0]["event_id"] == WINDOWS_WAKE_EVENT_ID


def test_parse_member_topology_refuses_undeclared_and_cyclic_via_targets() -> None:
    doc, _ = _build_eight_member_registry()
    doc["machines"]["member-2"]["ssh"]["gateway"]["via"] = "nonexistent-host"
    with pytest.raises(Refused, match="invalid-via-declaration"):
        parse_member_topology(doc, "fleet-mesh", "member-1")

    cyclic, _ = _build_eight_member_registry()
    cyclic["machines"]["member-2"]["ssh"]["gateway"]["via"] = "member-3"
    cyclic["machines"]["member-3"]["ssh"]["gateway"]["via"] = "member-2"
    with pytest.raises(Refused, match="cyclic-via-declaration"):
        parse_member_topology(cyclic, "fleet-mesh", "member-1")


def test_supervisor_applies_backoff_delays_on_transient_spawn_failures(tmp_path: Path) -> None:
    spec = ReverseConnectorSpec(
        gateway_alias="gw-host",
        reverse_port=24201,
        local_sshd_port=2222,
        identity_file=tmp_path / "id_ed25519",
    )
    argv = build_reverse_connector_argv(spec)
    delays: list[float] = []

    def always_fail(_argv: list[str]) -> Any:
        raise OSError("transient network wake failure")

    sup = ChildScopedRelaySupervisor(
        argv, spawner=always_fail, sleeper=delays.append, max_retries=3, base_backoff=0.5,
    )
    outcome = sup.ensure_running()
    assert outcome["ok"] is False
    assert outcome["attempts"] == 3
    assert delays == [0.5, 1.0]
