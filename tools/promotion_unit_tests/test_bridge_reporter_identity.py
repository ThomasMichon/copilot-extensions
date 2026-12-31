"""Actor-free duplicate-topology naming decisions, independent of transport."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "plugins/agent-bridge/src/agent_bridge/routes/execution_context.py"


@dataclass
class Context:
    execution_machine: str


def reporter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    package_name = "_reporter_identity"
    for name in (package_name, package_name + ".routes"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    dependencies: dict[str, dict[str, object]] = {
        "fastapi": {
            "APIRouter": lambda **_kwargs: SimpleNamespace(get=lambda *_a, **_kw: lambda fn: fn),
            "HTTPException": RuntimeError, "Query": lambda **_kwargs: None, "Request": object,
        },
        "yaml": {},
        "machine_transport": {
            "MachineEntry": object, "parse_machines_yaml": object,
            "resolve_local_execution_context": object,
        },
        package_name + ".models": {"ServiceConfig": object},
    }
    for name, members in dependencies.items():
        dependency = ModuleType(name)
        dependency.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, dependency)
    name = package_name + ".routes.execution_context"
    spec = importlib.util.spec_from_file_location(name, ROOT / SOURCE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def entry(**changes: object) -> SimpleNamespace:
    fields = dict(
        key="machine", hostname="observed-host", alias="short", execution_platform="windows",
        physical_host="family", compatibility_aliases=("old", "older"),
        ssh_environments=[
            SimpleNamespace(name="windows", alias="machine", port=22),
            SimpleNamespace(name="wsl", alias="machine-wsl", port=2200),
        ],
        display_name="First", ssh_ready=True,
    )
    fields.update(changes)
    return SimpleNamespace(**fields)


def resolve_pair(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, first: SimpleNamespace, second: SimpleNamespace,
) -> dict[str, object]:
    records = {Path("first.yaml"): first, Path("second.yaml"): second}
    monkeypatch.setattr(module, "_machine_entries", lambda path: {"machine": records[path]})

    def resolve(entries: dict[str, object], *, hostname: str, environment: str) -> Context:
        assert entries == {"machine": second}
        assert (hostname, environment) == ("observed-host", "windows")
        return Context("machine")

    monkeypatch.setattr(module, "resolve_local_execution_context", resolve)
    config = SimpleNamespace(topologies={
        str(index): SimpleNamespace(machines_yaml=str(path)) for index, path in enumerate(records)
    })
    context: dict[str, object] = module.current_context(config, "observed-host", "windows")
    return context


def test_equivalent_reporter_names_ignore_profile_order_and_connection_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = reporter(monkeypatch)
    second = entry(
        display_name="Second", ssh_ready=False, compatibility_aliases=("older", "old"),
        ssh_environments=[
            SimpleNamespace(name="wsl", alias="machine-wsl", port=2222),
            SimpleNamespace(name="windows", alias="machine", port=2223),
        ],
    )
    assert resolve_pair(monkeypatch, module, entry(), second) == {
        "schema": "agent-bridge.execution-context/v1", "context": {"execution_machine": "machine"},
    }


@pytest.mark.parametrize("changes", [
    {"hostname": "other-host"},
    {"alias": "other-alias"},
    {"execution_platform": "wsl"},
    {"physical_host": "other-family"},
    {"compatibility_aliases": ("different",)},
    {"ssh_environments": [SimpleNamespace(name="windows", alias="other-alias", port=22)]},
], ids=["hostname", "alias", "platform", "family", "compatibility-alias", "ssh-alias"])
def test_conflicting_reporter_names_refuse_before_shared_resolution(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object],
) -> None:
    module = reporter(monkeypatch)
    with pytest.raises(ValueError, match="conflicting machine definitions"):
        resolve_pair(monkeypatch, module, entry(), entry(**changes))
