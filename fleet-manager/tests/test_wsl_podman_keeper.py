"""Unit tests for Windows <host>-wsl cold-boot Podman keeper contract and eligibility gate."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import Any

import pytest
from fleet_manager.planning import PlanError
from fleet_manager.wsl_podman_keeper import (
    DEFAULT_KEEPER_MODULE,
    KEEPER_SCHEMA,
    WslPodmanKeeperSpec,
    WslPodmanKeeperStatus,
    check_mdb_wsl_eligibility,
    main,
    render_keeper_task_spec,
    render_keeper_task_xml,
)

NOW = 1_800_000_000


def _keeper_spec(**overrides: Any) -> WslPodmanKeeperSpec:
    base = WslPodmanKeeperSpec(
        machine="example-mdb2-wsl",
        distro="Ubuntu-24.04",
        wsl_user="svc-example",
        wsl_uid=1000,
        principal=r"EXAMPLEHOST\svc-example",
    )
    return replace(base, **overrides) if overrides else base


def _healthy_status(**overrides: Any) -> WslPodmanKeeperStatus:
    base = WslPodmanKeeperStatus(
        machine="example-mdb2-wsl",
        installed=True,
        cold_boot_verified=True,
        podman_socket_ready=True,
        periphery_connected=True,
        last_verified_at=NOW - 60,
        trigger="AtStartup",
        logon_type="S4U",
    )
    return replace(base, **overrides) if overrides else base


def test_render_keeper_task_spec_pythonw_and_conhost_headless() -> None:
    spec_py = _keeper_spec(wrapper_mode="pythonw", trigger="AtStartup", logon_type="S4U")
    rendered = render_keeper_task_spec(spec_py)
    assert rendered == render_keeper_task_spec(spec_py)
    assert rendered["schema"] == KEEPER_SCHEMA
    assert rendered["cold_boot_capable"] is True
    assert rendered["action"]["executable"].lower().endswith("pythonw.exe")
    assert rendered["action"]["arguments"][:3] == ["-I", "-m", DEFAULT_KEEPER_MODULE]
    assert rendered["action"]["bare_wsl_forbidden"] is True
    assert rendered["settings"]["execution_time_limit"] == "PT0S"
    assert rendered["settings"]["restart_count"] == 3
    assert rendered["settings"]["hidden"] is True
    assert rendered["principal"]["logon_type"] == "S4U"
    assert "AtStartup + S4U" in rendered["principal"]["logon_semantics"]

    xml = render_keeper_task_xml(spec_py)
    assert "<BootTrigger><Enabled>true</Enabled></BootTrigger>" in xml
    assert "<LogonType>S4U</LogonType>" in xml
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml
    assert "<Hidden>true</Hidden>" in xml
    assert "pythonw.exe" in xml
    assert f"-I -m {DEFAULT_KEEPER_MODULE}" in xml

    # conhost-headless wrapper mode
    spec_conhost = _keeper_spec(wrapper_mode="conhost-headless")
    rendered_ch = render_keeper_task_spec(spec_conhost)
    assert rendered_ch["action"]["executable"].lower().endswith("conhost.exe")
    assert rendered_ch["action"]["arguments"][0] == "--headless"
    assert rendered_ch["action"]["arguments"][1].lower().endswith("wsl.exe")

    # AtLogon + InteractiveToken explicitly marked NOT cold-boot capable
    spec_logon = _keeper_spec(trigger="AtLogon", logon_type="InteractiveToken")
    rendered_logon = render_keeper_task_spec(spec_logon)
    assert rendered_logon["cold_boot_capable"] is False
    assert "AtLogon" in rendered_logon["principal"]["logon_semantics"]
    xml_logon = render_keeper_task_xml(spec_logon)
    assert "<LogonTrigger><Enabled>true</Enabled></LogonTrigger>" in xml_logon


def test_keeper_entrypoint_main_dry_run_and_headless_spawn(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_args = [
        "--distro", "Ubuntu-24.04",
        "--user", "svc-example",
        "--wsl-exe", r"C:\Windows\System32\wsl.exe",
        "--podman-socket", "/run/user/1000/podman/podman.sock",
        "--periphery-unit", "komodo-periphery.service",
    ]
    assert main([*cli_args, "--dry-run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == KEEPER_SCHEMA
    assert payload["headless"] is True
    assert payload["argv"][0].lower().endswith("wsl.exe")
    assert payload["argv"][1:5] == ["-d", "Ubuntu-24.04", "--user", "svc-example"]

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def fake_runner(cmd: list[str], kwargs: dict[str, Any]) -> int:
        captured.append((cmd, kwargs))
        return 0

    assert main(cli_args, runner=fake_runner) == 0
    assert len(captured) == 1
    if os.name == "nt":
        assert "creationflags" in captured[0][1]

    with pytest.raises(PlanError, match="non-root"):
        main([
            "--distro", "Ubuntu-24.04",
            "--user", "root",
            "--podman-socket", "/run/user/1000/podman/podman.sock",
            "--dry-run",
        ])
    with pytest.raises(PlanError, match="Docker or rootful"):
        main([
            "--distro", "Ubuntu-24.04",
            "--user", "svc-example",
            "--podman-socket", "/var/run/docker.sock",
            "--dry-run",
        ])


def test_keeper_spec_refuses_bare_console_and_invalid_combinations() -> None:
    # AtStartup cannot use InteractiveToken
    with pytest.raises(PlanError, match="InteractiveToken"):
        _keeper_spec(trigger="AtStartup", logon_type="InteractiveToken")

    # pythonw wrapper refuses console python.exe or bare wsl.exe
    with pytest.raises(PlanError, match="pythonw.exe"):
        _keeper_spec(pythonw_path=r"C:\Program Files\Python311\python.exe")
    with pytest.raises(PlanError, match="pythonw.exe"):
        _keeper_spec(pythonw_path=r"C:\Windows\System32\wsl.exe")

    # conhost-headless refuses bare wsl.exe
    with pytest.raises(PlanError, match="conhost.exe"):
        _keeper_spec(wrapper_mode="conhost-headless", conhost_path=r"C:\Windows\System32\wsl.exe")

    # ExecutionTimeLimit must stay PT0S
    with pytest.raises(PlanError, match="PT0S"):
        _keeper_spec(execution_time_limit="PT72H")

    # Non-root WSL user & matching UID socket enforced
    with pytest.raises(PlanError, match="non-root"):
        _keeper_spec(wsl_user="root")
    with pytest.raises(PlanError, match="socket"):
        _keeper_spec(podman_socket="/var/run/docker.sock")
    with pytest.raises(PlanError, match="match wsl_uid"):
        _keeper_spec(podman_socket="/run/user/2000/podman/podman.sock")


def test_check_mdb_wsl_eligibility_passes_when_all_proofs_are_fresh() -> None:
    status = _healthy_status()
    verdict = check_mdb_wsl_eligibility("example-mdb2-wsl", status, now=NOW)
    assert verdict.eligible is True
    assert verdict.reason_code == "eligible"
    assert verdict.blockers == ()

    # Dict payload with ALL explicit fields accepted
    verdict_dict = check_mdb_wsl_eligibility(
        "example-mdb2-wsl",
        {
            "machine": "example-mdb2-wsl",
            "installed": True,
            "cold_boot_verified": True,
            "podman_socket_ready": True,
            "periphery_connected": True,
            "last_verified_at": NOW - 10,
            "trigger": "AtStartup",
            "logon_type": "S4U",
        },
        now=NOW,
    )
    assert verdict_dict.eligible is True


@pytest.mark.parametrize(
    "payload,expected_reason",
    [
        (None, "keeper-status-missing"),
        ({"installed": True}, "keeper-status-incomplete"),
        # Missing machine, trigger, or logon_type must NEVER default to passing!
        (
            {
                "installed": True,
                "cold_boot_verified": True,
                "podman_socket_ready": True,
                "periphery_connected": True,
                "last_verified_at": NOW - 10,
                "trigger": "AtStartup",
                "logon_type": "S4U",
            },
            "keeper-status-incomplete",
        ),
        (
            {
                "machine": "example-mdb2-wsl",
                "installed": True,
                "cold_boot_verified": True,
                "podman_socket_ready": True,
                "periphery_connected": True,
                "last_verified_at": NOW - 10,
                "logon_type": "S4U",
            },
            "keeper-status-incomplete",
        ),
        (
            {
                "machine": "example-mdb2-wsl",
                "installed": True,
                "cold_boot_verified": True,
                "podman_socket_ready": True,
                "periphery_connected": True,
                "last_verified_at": NOW - 10,
                "trigger": "AtStartup",
            },
            "keeper-status-incomplete",
        ),
        ("invalid", "keeper-status-invalid"),
        (_healthy_status(machine="example-other-wsl"), "keeper-machine-mismatch"),
        (_healthy_status(installed=False), "keeper-not-installed"),
        (_healthy_status(trigger="AtLogon", logon_type="InteractiveToken"), "keeper-not-cold-boot-trigger"),
        (_healthy_status(trigger="AtStartup", logon_type="Password"), "keeper-not-cold-boot-trigger"),
        (_healthy_status(cold_boot_verified=False), "cold-boot-unverified"),
        (_healthy_status(podman_socket_ready=False), "podman-socket-not-ready"),
        (_healthy_status(periphery_connected=False), "periphery-not-connected"),
        (_healthy_status(last_verified_at=0), "verification-timestamp-missing"),
        (_healthy_status(last_verified_at=NOW + 120), "verification-timestamp-in-future"),
        (_healthy_status(last_verified_at=NOW - 901), "verification-stale"),
    ],
)
def test_check_mdb_wsl_eligibility_fail_closed_matrix(
    payload: Any, expected_reason: str,
) -> None:
    verdict = check_mdb_wsl_eligibility("example-mdb2-wsl", payload, now=NOW, max_age_seconds=900)
    assert verdict.eligible is False
    assert verdict.reason_code == expected_reason
    assert expected_reason in verdict.blockers
