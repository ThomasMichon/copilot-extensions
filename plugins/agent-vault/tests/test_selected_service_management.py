"""Explicit generation management cannot certify a stale ready incumbent."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

import pytest
import tomllib

from agent_vault import launch, service
from agent_vault import service_generation as generation


def test_application_start_callback_budget_covers_generation_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = Path(__file__).resolve().parents[1]
    repository = plugin.parents[1]
    monkeypatch.syspath_prepend(str(repository / "tools"))
    from runtime_application_project import emit, install_callbacks

    metadata = tomllib.loads((plugin / "pyproject.toml").read_text(encoding="utf-8"))
    distribution = metadata["project"]["name"]
    version = metadata["project"]["version"]
    wheel_name = re.sub(r"[-_.]+", "_", distribution).lower()
    application_settings = metadata["tool"]["copilot-extensions"]["application"]
    setup, start = install_callbacks("agent-vault", metadata=metadata)
    wheel = tmp_path / f"{wheel_name}-{version}-py3-none-any.whl"
    wheel.write_bytes(b"fixture")
    application = emit(
        tmp_path / "application",
        distribution=distribution,
        version=version,
        requires_python=">=3.11",
        commands=metadata["project"]["scripts"],
        setup=setup,
        start=start,
        callback_timeout_seconds=application_settings["callback_timeout_seconds"],
        wheels={distribution: wheel},
    )
    declaration = json.loads((application / "application.json").read_text(encoding="utf-8"))

    assert declaration["start"] == ["__source-start"]
    assert declaration["callback_timeout_seconds"] == {"start": 360}


def _health(identity: str) -> dict[str, Any]:
    return {
        "ok": True, "pid": 123, "generation_protocol": 1,
        "runtime_generation": identity, "accepting_work": True,
        "serving_context": {
            "state": "verified", "context": "windows-interactive", "primary_at_start": "readable",
        },
    }


@pytest.fixture
def selected_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, identity in (("current", "a" * 32), ("other", "b" * 32)):
        marker = tmp_path / "versions" / name / ".runtime-bootstrap"
        marker.mkdir(parents=True)
        (marker / "runtime-generation").write_text(identity, encoding="utf-8")
    (tmp_path / "current-version").write_text("current", encoding="utf-8")
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "PROCESS_SLOT", tmp_path / "versions" / "current")
    monkeypatch.setattr(generation, "PROCESS_GENERATION", "a" * 32)
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(generation, "read_endpoint", lambda _: None)
    monkeypatch.setattr(launch, "request_interactive_owner", lambda: False)
    return tmp_path


def test_explicit_ensure_replaces_a_healthy_older_generation(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = _health("older")
    launches: list[list[str]] = []

    def spawn(arguments: list[str]) -> None:
        launches.append(arguments)
        status.update(_health("a" * 32))

    monkeypatch.setattr(generation, "endpoint_health", lambda _: status)
    monkeypatch.setattr(launch, "spawn_service", spawn)
    assert generation.ensure_selected()
    assert launches == [["--foreground", "--persistent"]]


def test_ready_selected_generation_is_idempotent(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(generation, "endpoint_health", lambda _: _health("a" * 32))
    monkeypatch.setattr(
        launch, "spawn_service", lambda _: pytest.fail("ready current service must not restart"),
    )
    assert generation.ensure_selected()


@pytest.mark.parametrize("entry", ["helper", "native-cli"])
def test_ensure_selected_waits_for_a_slow_writer_handoff(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    elapsed = [0.0]
    launches: list[list[str]] = []
    probes = [0]

    def sleep(interval: float) -> None:
        elapsed[0] += max(interval, 30.0)

    def health(_: object) -> dict[str, Any]:
        probes[0] += 1
        return _health("older" if elapsed[0] < 120.0 else "a" * 32)

    monkeypatch.setattr(
        generation, "time",
        SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep),
    )
    monkeypatch.setattr(generation, "endpoint_health", health)
    monkeypatch.setattr(launch, "spawn_service", lambda arguments: launches.append(arguments))

    if entry == "native-cli":
        from agent_vault import service_arguments

        monkeypatch.setattr(
            service_arguments, "parse_service_arguments",
            lambda: SimpleNamespace(verbose=False, ensure_selected=True),
        )
        with pytest.raises(SystemExit) as result:
            service.main()
        assert result.value.code == 0
    else:
        assert generation.ensure_selected(timeout=300.0)
    assert elapsed[0] >= 120.0
    assert probes[0] == 6
    assert launches == [["--foreground", "--persistent"]]


def test_ensure_selected_default_timeout_stays_one_minute(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = [0.0]
    probes = [0]

    def sleep(interval: float) -> None:
        elapsed[0] += max(interval, 30.0)

    def health(_: object) -> dict[str, Any]:
        probes[0] += 1
        return _health("older")

    monkeypatch.setattr(
        generation, "time",
        SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep),
    )
    monkeypatch.setattr(generation, "endpoint_health", health)
    monkeypatch.setattr(launch, "spawn_service", lambda _arguments: None)

    assert generation.ensure_selected() is False
    assert elapsed[0] == 60.0
    assert probes[0] == 3


@pytest.mark.parametrize("change_during_probe", [False, True])
@pytest.mark.parametrize("peer_current", [False, True])
def test_ready_process_loses_management_authority_after_reselection(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch, change_during_probe: bool,
    peer_current: bool,
) -> None:
    marker = selected_root / "current-version"

    def health(_: object) -> dict[str, Any]:
        marker.write_text("other", encoding="utf-8")
        return _health("a" * 32 if peer_current else "older")

    if not change_during_probe:
        marker.write_text("other", encoding="utf-8")
    monkeypatch.setattr(
        generation, "endpoint_health",
        health if change_during_probe else lambda _: pytest.fail("unselected owner must not probe"),
    )
    monkeypatch.setattr(
        launch, "spawn_service", lambda _: pytest.fail("unselected owner must not launch"),
    )
    assert generation.ensure_selected() is False


def test_reselection_during_incoming_readiness_cannot_report_success(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes = 0
    launches: list[list[str]] = []

    def health(_: object) -> dict[str, Any]:
        nonlocal probes
        probes += 1
        if probes > 1:
            (selected_root / "current-version").write_text("other", encoding="utf-8")
        return _health("older" if probes == 1 else "a" * 32)

    monkeypatch.setattr(generation, "endpoint_health", health)
    monkeypatch.setattr(launch, "spawn_service", lambda arguments: launches.append(list(arguments)))
    assert generation.ensure_selected() is False
    assert len(launches) == 1
    assert probes == 2


def test_older_ready_peer_does_not_hide_incoming_readiness_failure(
    selected_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter((0.0, 0.0, 2.0))
    launches: list[list[str]] = []
    sleep: Callable[[float], None] = lambda _: None
    monkeypatch.setattr(
        generation, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=sleep),
    )
    monkeypatch.setattr(generation, "endpoint_health", lambda _: _health("older"))
    monkeypatch.setattr(launch, "spawn_service", lambda arguments: launches.append(list(arguments)))
    assert generation.ensure_selected(timeout=1.0) is False
    assert launches == [["--foreground", "--persistent"]]
