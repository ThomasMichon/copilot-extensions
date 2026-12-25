"""Keep scheduler tests off native managers unless they supply a private fixture."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import sys
from typing import Any, NoReturn

import pytest

from agent_machines import systemd_manager_reader

_NATIVE_PLATFORM = sys.platform


@pytest.fixture(autouse=True)
def forbid_unmocked_systemd_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner-only mock cannot isolate the scheduler's direct D-Bus boundary."""
    def refuse(address: str) -> NoReturn:
        pytest.fail("scheduler test requires a private manager-bus fixture")

    monkeypatch.setattr(systemd_manager_reader, "_new_bus", refuse)


@pytest.fixture
def private_retirement_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., list[Any]]:
    if _NATIVE_PLATFORM != "linux":
        pytest.skip("private Linux manager fixtures require native Linux dependencies")

    def install(
        home: Path, kind: str = "fleet", *, loaded: bool = True,
        change: Callable[[Any, Any], Any] | None = None,
    ) -> list[Any]:
        from agent_machines import systemd_manager_defaults as defaults
        from .test_linux_scheduler_retirement import RetirementBus
        from . import test_systemd_manager_defaults as defaults_fixture

        connections: list[Any] = []

        def connect(address: str) -> Any:
            instance: Any = RetirementBus(home, kind, existing_files=True)
            instance.address = address
            if not loaded:
                instance.loaded.clear()
                instance.timer_active = False
            if change is not None:
                instance.change = change
            connections.append(instance)
            return instance

        monkeypatch.setattr(systemd_manager_reader, "_new_bus", connect)
        monkeypatch.setattr(
            defaults, "read_process_defaults", lambda manager: getattr(defaults_fixture, "PROCESS"),
        )
        return connections

    return install


@pytest.fixture
def private_scheduler_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., list[Any]]:
    if _NATIVE_PLATFORM != "linux":
        pytest.skip("private Linux manager fixtures require native Linux dependencies")

    def install(
        home: Path, kind: str, tier: str = "sweep", *, unavailable: bool = False,
        present: bool = False, change: Callable[[Any, Any], Any] | None = None,
    ) -> list[Any]:
        from agent_machines import systemd_manager_defaults as defaults
        from .test_linux_scheduler_registration import RegistrationBus
        from . import test_systemd_manager_defaults as defaults_fixture

        connections: list[Any] = []
        loaded = present

        def connect(address: str) -> Any:
            instance: Any = RegistrationBus(
                home, kind, present=loaded, tier=tier, seed_files=False,
            )
            instance.address = address
            if unavailable:
                instance.connect_error = FileNotFoundError("fixture account bus is absent")
            if change is not None:
                instance.change = change
            disconnect = instance.disconnect

            def close() -> None:
                nonlocal loaded
                loaded = bool(instance.loaded) and all(
                    (instance.directory / name).is_file() for name in instance.names
                )
                disconnect()

            instance.disconnect = close
            connections.append(instance)
            return instance

        monkeypatch.setattr(systemd_manager_reader, "_new_bus", connect)
        monkeypatch.setattr(
            defaults, "read_process_defaults", lambda manager: getattr(defaults_fixture, "PROCESS"),
        )
        return connections

    return install
