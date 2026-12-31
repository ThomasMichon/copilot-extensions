"""Unit tests for workstation federation opt-in and self-healing Gateway tunnel conduit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fleet_manager.__main__ import main
from fleet_manager.planning import PlanError
from fleet_manager.workstation_opt_in import (
    WorkstationOptInSpec,
    apply_workstation_opt_in,
    build_service_federation_envelopes,
    run_gateway_tunnel_conduit,
)


def test_workstation_opt_in_projects_all_five_envelopes_and_vault_relay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fed_dir = tmp_path / "federation"
    vault_home = tmp_path / "agent-vault"
    launcher_dir = tmp_path / "launchers"
    grants_file = tmp_path / "grants.json"
    grants_file.write_text(
        json.dumps(
            [
                {
                    "principal": "fleet-pull-requests",
                    "source": "copilot-extensions",
                    "account": "example-user",
                    "recipient": "fleet-pull-requests",
                    "host": "github.com",
                    "action": "get-github-token",
                }
            ]
        ),
        encoding="utf-8",
    )

    rc = main(
        [
            "workstation-opt-in",
            "--fleet",
            "demo-fleet",
            "--gateway",
            "ctrl-gateway",
            "--ssh-target",
            "operator@controller-cde",
            "--federation-dir",
            str(fed_dir),
            "--conduit-file",
            str(tmp_path / "conduit" / "gateway-conduit.json"),
            "--ca-file",
            str(tmp_path / "tls" / "gateway-ca.pem"),
            "--client-proof-key-file",
            str(tmp_path / "keys" / "fleet-client.pem"),
            "--vault-custodian",
            "--vault-home-dir",
            str(vault_home),
            "--vault-principal",
            "workstation-vault",
            "--vault-slot",
            "workstation-vault",
            "--vault-installation",
            "workstation-vault-v1",
            "--vault-proof-key-file",
            str(tmp_path / "keys" / "workstation-vault.pem"),
            "--vault-account-policy-file",
            str(tmp_path / "vault-account-policy.json"),
            "--vault-grants-file",
            str(grants_file),
            "--launcher-dir",
            str(launcher_dir),
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert set(summary["federation_envelopes"]) == {
        "chat",
        "dispatch",
        "index",
        "pull-requests",
        "vault",
    }

    dispatch_doc = json.loads((fed_dir / "dispatch.json").read_text(encoding="utf-8"))
    assert dispatch_doc["schema"] == "copilot-extensions.service-federation"
    assert dispatch_doc["version"] == 1
    assert dispatch_doc["mode"] == "federated-central"
    assert dispatch_doc["gateway"]["path_prefix"] == "/api/v1/dispatch"
    assert dispatch_doc["auth"]["principal"] == "fleet-client"

    vault_doc = json.loads((fed_dir / "vault.json").read_text(encoding="utf-8"))
    assert vault_doc["mode"] == "credential-custodian"
    assert vault_doc["auth"]["principal"] == "workstation-vault"

    relay_doc = json.loads((vault_home / "federated-relay.json").read_text(encoding="utf-8"))
    assert relay_doc["schema"] == "agent-vault.federated-relay"
    assert relay_doc["mode"] == "federated-relay"
    assert len(relay_doc["grants"]) == 1

    profile_doc = json.loads((vault_home / "runtime-profile.json").read_text(encoding="utf-8"))
    assert profile_doc == {
        "schema": "agent-vault.runtime-profile",
        "version": 1,
        "profile": "federated-relay",
    }

    assert (launcher_dir / "fleet-gateway-conduit.service").is_file()
    assert (launcher_dir / "start-fleet-gateway-conduit.ps1").is_file()


def test_workstation_opt_in_prewrite_validation_port_ipv6_and_conduit_lease(tmp_path: Path) -> None:
    from fleet_manager.workstation_opt_in import (
        _conduit_owner_lease,
        _format_local_forward_spec,
        render_workstation_conduit_launchers,
    )

    assert _format_local_forward_spec("::1", 8443, 8443) == "[::1]:8443:127.0.0.1:8443"
    assert _format_local_forward_spec("127.0.0.1", 8443, 8443) == "127.0.0.1:8443:127.0.0.1:8443"

    # Invalid origin port fails closed before writing any files
    with pytest.raises(PlanError, match="port"):
        apply_workstation_opt_in(
            WorkstationOptInSpec(
                fleet="demo-fleet",
                gateway="ctrl-gw",
                ssh_target="operator@controller",
                gateway_origin="https://fleet-gateway:70000",
                federation_dir=tmp_path / "bad-port-fed",
                conduit_file=str(tmp_path / "gateway-conduit.json"),
                ca_file=str(tmp_path / "ca.pem"),
                client_proof_key_file=str(tmp_path / "client.pem"),
            )
        )
    assert not (tmp_path / "bad-port-fed").exists()

    # Invalid custodian invocation (missing vault_installation / empty grants) leaves existing files untouched
    fed_dir = tmp_path / "incumbent-fed"
    apply_workstation_opt_in(
        WorkstationOptInSpec(
            fleet="demo-fleet",
            gateway="ctrl-gw",
            ssh_target="operator@controller",
            federation_dir=fed_dir,
            conduit_file=str(tmp_path / "gateway-conduit.json"),
            ca_file=str(tmp_path / "ca.pem"),
            client_proof_key_file=str(tmp_path / "client.pem"),
        )
    )
    incumbent_vault = (fed_dir / "vault.json").read_bytes()
    with pytest.raises(PlanError, match="vault_custodian"):
        apply_workstation_opt_in(
            WorkstationOptInSpec(
                fleet="demo-fleet",
                gateway="ctrl-gw",
                ssh_target="operator@controller",
                federation_dir=fed_dir,
                conduit_file=str(tmp_path / "gateway-conduit.json"),
                ca_file=str(tmp_path / "ca.pem"),
                client_proof_key_file=str(tmp_path / "client.pem"),
                vault_custodian=True,
                vault_home_dir=tmp_path / "vault-home",
                vault_principal="v1",
                vault_proof_key_file=str(tmp_path / "v1.pem"),
                vault_installation=None,
            )
        )
    assert (fed_dir / "vault.json").read_bytes() == incumbent_vault

    # Systemd ExecStart escapes $ as $$, forwards --ca-file, and renders scheduled-task script when requested
    launchers = render_workstation_conduit_launchers(
        WorkstationOptInSpec(
            fleet="demo-fleet",
            gateway="ctrl-gw",
            ssh_target="operator@controller",
            federation_dir=fed_dir,
            conduit_file="/var/lib/${ENV}/gateway-conduit.json",
            ca_file="/etc/ca.pem",
            client_proof_key_file="/etc/key.pem",
            windows_scheduled_task=True,
        )
    )
    assert "/var/lib/$${ENV}/gateway-conduit.json" in launchers["fleet-gateway-conduit.service"]
    assert "--ca-file" in launchers["fleet-gateway-conduit.service"]
    assert "/etc/ca.pem" in launchers["fleet-gateway-conduit.service"]
    assert "'--ca-file', '/etc/ca.pem'" in launchers["start-fleet-gateway-conduit.ps1"]
    assert "Register-ScheduledTask" in launchers["register-fleet-gateway-conduit-task.ps1"]

    # Second conduit instance cannot clobber a held conduit heartbeat
    conduit_path = tmp_path / "held" / "gateway-conduit.json"
    conduit_path.parent.mkdir(parents=True, exist_ok=True)
    conduit_path.write_text('{"state":"ready"}\n', encoding="utf-8")
    with _conduit_owner_lease(conduit_path), pytest.raises(PlanError, match="lease"):
        run_gateway_tunnel_conduit(
            ssh_target="operator@controller",
            gateway_origin="https://fleet-gateway:8443",
            conduit_file=conduit_path,
            max_iterations=1,
            runtime_root=tmp_path / "rt2",
            registry_root=tmp_path / "reg2",
            probe_fn=lambda _h, _p: True,
            spawn_fn=_FakeProc,
        )
    assert json.loads(conduit_path.read_text(encoding="utf-8")) == {"state": "ready"}


def test_workstation_opt_in_pure_consumer_and_fail_closed(tmp_path: Path) -> None:
    spec = WorkstationOptInSpec(
        fleet="demo-fleet",
        gateway="ctrl-gw",
        ssh_target="operator@controller",
        federation_dir=tmp_path / "fed",
        conduit_file=str(tmp_path / "gateway-conduit.json"),
        ca_file=str(tmp_path / "ca.pem"),
        client_proof_key_file=str(tmp_path / "client.pem"),
    )
    dry = apply_workstation_opt_in(spec, launcher_dir=tmp_path / "launchers", dry_run=True)
    assert dry["dry_run"] is True
    assert not (tmp_path / "fed").exists()
    assert not (tmp_path / "launchers").exists()

    res = apply_workstation_opt_in(spec)
    assert res["vault_custodian"] is False
    assert res["vault_files"] == {}
    vault_doc = json.loads((tmp_path / "fed" / "vault.json").read_text(encoding="utf-8"))
    assert vault_doc["mode"] == "federated-read"

    with pytest.raises(PlanError, match="ssh_target"):
        build_service_federation_envelopes(
            WorkstationOptInSpec(
                fleet="demo-fleet",
                gateway="ctrl-gw",
                ssh_target="-oProxyCommand=bad",
                federation_dir=tmp_path / "fed",
                conduit_file=str(tmp_path / "gateway-conduit.json"),
                ca_file=str(tmp_path / "ca.pem"),
                client_proof_key_file=str(tmp_path / "client.pem"),
            )
        )


class _FakeProc:
    def __init__(self, fail_after_polls: int | None = None) -> None:
        self._polls = 0
        self._fail_after = fail_after_polls
        self.terminated = False

    def poll(self) -> int | None:
        self._polls += 1
        if self.terminated:
            return 0
        if self._fail_after is not None and self._polls > self._fail_after:
            return 255
        return None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float = 1.0) -> int:
        _ = timeout
        return 0

    def kill(self) -> None:
        self.terminated = True


def test_gateway_tunnel_conduit_heartbeats_restarts_and_stops_cleanly(tmp_path: Path) -> None:
    conduit_path = tmp_path / "conduit" / "gateway-conduit.json"
    procs: list[_FakeProc] = []

    def fake_spawn() -> _FakeProc:
        proc = _FakeProc(fail_after_polls=2 if not procs else None)
        procs.append(proc)
        return proc

    observed_docs: list[dict[str, object]] = []
    now = 1_766_100_000.0

    def on_sleep(_sec: float) -> None:
        observed_docs.append(json.loads(conduit_path.read_text(encoding="utf-8")))

    summary = run_gateway_tunnel_conduit(
        ssh_target="operator@controller",
        gateway_origin="https://fleet-gateway:8443",
        conduit_file=conduit_path,
        max_iterations=4,
        runtime_root=tmp_path / "rt",
        registry_root=tmp_path / "reg",
        probe_fn=lambda _h, _p: True,
        spawn_fn=fake_spawn,
        now_fn=lambda: now,
        sleep_fn=on_sleep,
    )
    assert summary["heartbeats"] == 3
    assert summary["restarts"] == 1
    assert summary["final_state"] == "stopped"
    assert len(procs) == 2
    assert observed_docs[0]["state"] == "ready"
    assert observed_docs[1]["state"] == "stopped"
    assert observed_docs[2]["state"] == "ready"
    assert observed_docs[0]["version"] == 2
    assert float(str(observed_docs[0]["expires_at"])) == pytest.approx(now + 8.0)

    final_doc = json.loads(conduit_path.read_text(encoding="utf-8"))
    assert final_doc["state"] == "stopped"
    assert procs[-1].terminated is True
