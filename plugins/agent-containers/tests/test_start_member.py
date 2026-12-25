"""Regression tests for single-member and whole-fleet ``agent-containers start``."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from agent_containers import __main__ as cli_main
from agent_containers import config as config_mod
from agent_containers import external_driver, fleet, lifecycle, runtime_drivers
from agent_containers.config import (
    EXTERNAL_LIFECYCLE_OWNER,
    FLEET_LABEL,
    LIFECYCLE_OWNER_LABEL,
    RESTRICTED_PROFILE,
    ContainersConfig,
    FleetConfig,
)
from agent_containers.lifecycle import DockerContainerInfo

FAKE = Path(__file__).with_name("fake_runtime_driver.py")


@pytest.fixture(autouse=True)
def _isolated_bindings() -> Iterator[None]:
    runtime_drivers.clear_bindings()
    yield
    runtime_drivers.clear_bindings()


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path / "fake-runtime"
    root.mkdir()
    drivers = tmp_path / "drivers.d"
    drivers.mkdir()
    (drivers / "example-driver.json").write_text(
        json.dumps({
            "schema_version": 1,
            "name": "example-driver",
            "command": [sys.executable, str(FAKE)],
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_CONTAINERS_DRIVERS_DIR", str(drivers))
    monkeypatch.setenv("FAKE_DRIVER_ROOT", str(root))
    monkeypatch.delenv("FAKE_DRIVER_CAPS", raising=False)
    monkeypatch.delenv("FAKE_DRIVER_FAIL", raising=False)

    def state() -> dict[str, object]:
        path = root / "state.json"
        return (
            cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            if path.exists()
            else {"members": {}, "calls": []}
        )

    def write_state(doc: dict[str, object]) -> None:
        (root / "state.json").write_text(json.dumps(doc), encoding="utf-8")

    return SimpleNamespace(root=root, drivers=drivers, state=state, write_state=write_state)


@pytest.fixture
def no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(args: list[str], timeout: float = 30.0) -> None:
        raise RuntimeError("docker CLI not found on PATH")

    monkeypatch.setattr(lifecycle, "_docker", refuse)


def _member(
    name: str,
    *,
    fleet_name: str | None = "demo",
    state: str = "exited",
    security_profile: str = "trusted",
    owner: str | None = None,
    container_id: str = "a" * 64,
) -> DockerContainerInfo:
    labels: dict[str, str] = {}
    if fleet_name:
        labels[FLEET_LABEL] = fleet_name
    if owner:
        labels[LIFECYCLE_OWNER_LABEL] = owner
    return DockerContainerInfo(
        name=name,
        container_id=container_id,
        image="demo:latest",
        state=state,
        status="Up 2 minutes" if state == "running" else "Exited (0)",
        labels=labels,
        fleet=fleet_name,
        security_profile=security_profile,
    )


def _driver_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    size: int = 3,
) -> ContainersConfig:
    path = tmp_path / "containers.yaml"
    path.write_text(
        f"fleets:\n  example:\n    size: {size}\n    driver: example-driver\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_CONTAINERS_CONFIG", str(path))
    return config_mod.load_config(strict=True)


def test_start_single_driver_member_leaves_other_stopped_members_stopped(
    fake: SimpleNamespace,
    no_docker: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _driver_config(tmp_path, monkeypatch, size=3)

    fleet.reconcile_up(cfg, "example")
    assert lifecycle.cmd_stop(cfg, "example-2") == 0
    assert lifecycle.cmd_stop(cfg, "example-3") == 0

    before = len(cast(list[object], fake.state()["calls"]))
    started = fleet.start(cfg, "example-3")
    assert started == ["example-3"]

    calls_since = [
        (call["verb"], call["request"])
        for call in cast(list[dict[str, object]], fake.state()["calls"])[before:]
    ]
    start_calls = [cast(dict[str, object], req) for verb, req in calls_since if verb == "start"]
    assert len(start_calls) == 1
    assert start_calls[0]["name"] == "example-3"

    states = {c.name: c.state for c in lifecycle.list_containers(cfg)}
    assert states == {"example-1": "running", "example-2": "exited", "example-3": "running"}

    # Starting an already running and ready member is a no-op.
    assert fleet.start(cfg, "example-3") == []
    # Whole-fleet start still starts the remaining stopped member.
    assert fleet.start(cfg, "example") == ["example-2"]


def test_start_single_running_unready_driver_member_starts_only_that_member(
    fake: SimpleNamespace,
    no_docker: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _driver_config(tmp_path, monkeypatch, size=2)
    fleet.reconcile_up(cfg, "example")
    assert lifecycle.cmd_stop(cfg, "example-1") == 0

    state_doc = fake.state()
    members_doc = cast(dict[str, dict[str, object]], state_doc["members"])
    members_doc["example-2"]["ready"] = False
    fake.write_state(state_doc)

    member2 = lifecycle.get_container(cfg, "example-2")
    assert member2 is not None and member2.is_running and not external_driver.is_member_ready(member2)
    assert fleet.start(cfg, "example-2") == ["example-2"]
    states = {c.name: c.state for c in lifecycle.list_containers(cfg)}
    assert states == {"example-1": "exited", "example-2": "running"}


def test_start_unknown_target_on_driver_only_host_reports_clear_error(
    fake: SimpleNamespace,
    no_docker: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _driver_config(tmp_path, monkeypatch, size=1)

    with pytest.raises(RuntimeError, match="missing-1.*not defined"):
        fleet.start(cfg, "missing-1")


def test_start_single_docker_member_and_cli_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = ContainersConfig(fleets={"demo": FleetConfig(size=2)})
    members = [_member("demo-1", state="exited"), _member("demo-2", state="exited")]
    started: list[str] = []

    monkeypatch.setattr(cli_main, "load_config", lambda **kwargs: cfg)
    monkeypatch.setattr(lifecycle, "list_containers", lambda _cfg, **_kw: members)
    monkeypatch.setattr(fleet, "list_containers", lambda _cfg, **_kw: members)
    monkeypatch.setattr(fleet, "start_container", lambda name: started.append(name))

    assert cli_main.main(["start", "demo-2"]) == 0
    assert started == ["demo-2"]
    assert "Started: demo-2" in capsys.readouterr().out

    # Whole-fleet CLI dispatch against the same patched config starts remaining members.
    members[1].state = "running"
    assert cli_main.main(["start", "demo"]) == 0
    assert started == ["demo-2", "demo-1"]
    assert "Started: demo-1" in capsys.readouterr().out


def test_start_single_member_refuses_external_owner_and_drifted_restricted_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []
    monkeypatch.setattr(fleet, "start_container", lambda name: started.append(name))

    ext_cfg = ContainersConfig(
        fleets={"pilot": FleetConfig(lifecycle_owner=EXTERNAL_LIFECYCLE_OWNER)},
    )
    ext_member = _member("pilot-1", fleet_name="pilot", owner=EXTERNAL_LIFECYCLE_OWNER)
    monkeypatch.setattr(lifecycle, "list_containers", lambda _cfg, **_kw: [ext_member])
    with pytest.raises(RuntimeError, match="external lifecycle owner"):
        fleet.start(ext_cfg, "pilot-1")
    assert started == []

    # Restricted container with no matching restricted fleet config is refused.
    drifted_member = _member(
        "sandbox-1",
        fleet_name="sandbox",
        security_profile=RESTRICTED_PROFILE,
    )
    trusted_cfg = ContainersConfig(fleets={"sandbox": FleetConfig(size=1)})
    monkeypatch.setattr(lifecycle, "list_containers", lambda _cfg, **_kw: [drifted_member])
    with pytest.raises(RuntimeError, match="security profile does not match its fleet"):
        fleet.start(trusted_cfg, "sandbox-1")
    assert started == []

    # Restricted member failing restricted_policy_errors is refused.
    restricted_cfg = ContainersConfig(
        fleets={"sandbox": FleetConfig(size=1, security_profile=RESTRICTED_PROFILE)},
    )
    monkeypatch.setattr(
        lifecycle,
        "restricted_policy_errors",
        lambda *_a, **_kw: ["network is not none"],
    )
    with pytest.raises(RuntimeError, match="network is not none"):
        fleet.start(restricted_cfg, "sandbox-1")
    assert started == []

    # Satisfied restricted policy starts the single member.
    monkeypatch.setattr(
        lifecycle,
        "restricted_policy_errors",
        lambda *_a, **_kw: [],
    )
    assert fleet.start(restricted_cfg, "sandbox-1") == ["sandbox-1"]
    assert started == ["sandbox-1"]


def test_start_single_driver_member_ignores_unrelated_hung_driver(
    fake: SimpleNamespace,
    no_docker: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hung_script = tmp_path / "hung_driver.py"
    hung_marker = tmp_path / "hung-invoked"
    hung_script.write_text(
        "import pathlib, time\n"
        f"pathlib.Path({str(hung_marker)!r}).write_text('called', encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    (fake.drivers / "hung-driver.json").write_text(
        json.dumps({
            "schema_version": 1,
            "name": "hung-driver",
            "command": [sys.executable, str(hung_script)],
        }),
        encoding="utf-8",
    )
    path = tmp_path / "containers.yaml"
    path.write_text(
        "fleets:\n"
        "  example:\n"
        "    size: 2\n"
        "    driver: example-driver\n"
        "  stalled:\n"
        "    size: 1\n"
        "    driver: hung-driver\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_CONTAINERS_CONFIG", str(path))
    cfg = config_mod.load_config(strict=True)

    fleet.reconcile_up(cfg, "example")
    # Stop example-2 via direct driver dispatch (without full inventory).
    assert runtime_drivers.dispatch("example-2", "stop")[0]

    assert fleet.start(cfg, "example-2") == ["example-2"]
    assert not hung_marker.exists()
    # A missing member inside the healthy driver's namespace also stays scoped.
    with pytest.raises(RuntimeError, match="example-99.*not defined"):
        fleet.start(cfg, "example-99")
    assert not hung_marker.exists()


def test_start_unknown_or_unfiltered_docker_target_scans_inventory_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ContainersConfig(
        fleets={
            "docker-fleet": FleetConfig(size=1),
            "driver-fleet": FleetConfig(size=1, driver="example-driver"),
        },
    )
    list_calls = 0

    def fake_list(_cfg: ContainersConfig, **_kw: object) -> list[DockerContainerInfo]:
        nonlocal list_calls
        list_calls += 1
        return []

    monkeypatch.setattr(runtime_drivers, "scoped_member", lambda *_a, **_kw: (False, None))
    monkeypatch.setattr(lifecycle, "list_containers", fake_list)
    monkeypatch.setattr(
        lifecycle,
        "inspect_container",
        lambda name: (_ for _ in ()).throw(lifecycle.ContainerNotFoundError(name)),
    )

    with pytest.raises(RuntimeError, match="ghost-box.*not defined"):
        fleet.start(cfg, "ghost-box")
    assert list_calls == 1

    # Unfiltered Docker container resolved via direct inspect still scans inventory once.
    list_calls = 0
    started: list[str] = []
    monkeypatch.setattr(fleet, "start_container", lambda name: started.append(name))
    monkeypatch.setattr(
        lifecycle,
        "inspect_container",
        lambda name: {
            "Id": "b" * 64,
            "Name": f"/{name}",
            "State": {"Status": "exited"},
            "Config": {"Image": "custom:latest", "Labels": {}},
        },
    )
    assert fleet.start(cfg, "legacy-box") == ["legacy-box"]
    assert started == ["legacy-box"]
    assert list_calls == 1

