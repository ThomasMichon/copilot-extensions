"""Local-machine detection when the OS reports an FQDN or mDNS hostname."""

from unittest.mock import patch

import pytest

from agent_bridge import agent_registry
from agent_bridge.topology import MachineConfig, SshEnvironment


@pytest.mark.parametrize("platform", ["linux", ""])
def test_fqdn_hostname_falls_back_to_its_first_label(platform: str) -> None:
    machine = MachineConfig(
        key="borealis", display_name="Borealis", execution_platform=platform,
        ssh_environments=[SshEnvironment("linux", "borealis", shell="bash")],
    )
    with patch.object(agent_registry, "_detect_platform", return_value="linux"), \
            patch("socket.gethostname", return_value="borealis.local"):
        current, _ = agent_registry._detect_local_machine({machine.key: machine})
    assert current is machine


def test_full_fqdn_match_wins_over_its_first_label() -> None:
    machines = {
        key: MachineConfig(
            key=key, display_name=key, hostname=hostname, execution_platform="linux",
        )
        for key, hostname in (("lab-box", "box.lab"), ("box", ""))
    }
    with patch.object(agent_registry, "_detect_platform", return_value="linux"), \
            patch("socket.gethostname", return_value="box.lab"):
        current, _ = agent_registry._detect_local_machine(machines)
    assert current is not None
    assert current.key == "lab-box"


@pytest.mark.parametrize(("declared", "expected"), [("remote-host", None), ("box", "box")])
def test_unscoped_first_label_respects_an_explicit_hostname(
    declared: str, expected: str | None,
) -> None:
    machines = {"box": MachineConfig(key="box", display_name="Box", hostname=declared)}
    with patch.object(agent_registry, "_detect_platform", return_value="linux"), \
            patch("socket.gethostname", return_value="box.local"):
        current, _ = agent_registry._detect_local_machine(machines)
    assert (current.key if current is not None else None) == expected


def test_fqdn_first_label_does_not_match_a_different_host() -> None:
    machines = {"workstation": MachineConfig(
        key="workstation", display_name="Workstation", hostname="workstation",
        execution_platform="windows",
    )}
    with patch.object(agent_registry, "_detect_platform", return_value="windows"), \
            patch("socket.gethostname", return_value="unregistered-host.local"):
        current, _ = agent_registry._detect_local_machine(machines)
    assert current is None
