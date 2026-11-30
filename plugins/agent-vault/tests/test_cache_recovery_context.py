"""The real isolated inspector retains its caller's selected configuration."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import ParamSpec, TypeVar

import pytest

from agent_vault import cache_recovery, configuration_scope
from agent_vault.cache import PersistentCache
from agent_vault.cache_dpapi import CacheProtectionError
from agent_vault.invocation import use_configuration_root

isolated = import_module(".test_cache_recovery", __package__).isolated
P = ParamSpec("P")
R = TypeVar("R")


def _before(function: Callable[P, R], callback: Callable[[], None]) -> Callable[P, R]:
    def invoke(*args: P.args, **kwargs: P.kwargs) -> R:
        callback()
        return function(*args, **kwargs)

    return invoke


def _selection(base: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project, caller = (base.parent / name for name in ("selected-project", "caller"))
    project.mkdir()
    caller.mkdir()
    native = {
        "vaults": {
            name: {"kpdb": str(base.parent / f"{name}.kdbx")} for name in ("selected", "decoy")
        },
        "default_vault": "decoy",
    }
    (caller / "native.json").write_text(json.dumps(native), encoding="utf-8")
    (project / ".agent-vault.json").write_text(
        '{"enabled":true,"vault":"selected","group":"Selected"}',
        encoding="utf-8",
    )
    (caller / ".agent-vault.json").write_text(
        '{"enabled":true,"vault":"decoy","group":"Decoy"}',
        encoding="utf-8",
    )
    monkeypatch.delenv("KPDB")
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_VAULT_CONFIG", "native.json")
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.chdir(caller)
    return project, caller


@pytest.mark.parametrize("selection", ["invocation", "resident"])
def test_real_inspector_retains_selected_root_and_relative_native_file(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    project, caller = _selection(isolated, monkeypatch)
    if selection == "resident":
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", str(project))
    with (
        use_configuration_root(str(project))
        if selection == "invocation"
        else contextlib.nullcontext()
    ):
        cache = PersistentCache(isolated)
        assert cache.put("Example/value", "password", "fixture")
        before = {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
        assert cache.prepare() == {"state": "ready"}
        assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    assert Path.cwd() == caller
    assert not (project / "native.json").exists()


def test_real_inspector_revalidates_native_default_provenance(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import owned_process

    project, caller = _selection(isolated, monkeypatch)
    (caller / ".agent-vault.json").unlink()
    native = json.loads((caller / "native.json").read_text(encoding="utf-8"))
    native["default_configuration_root"] = str(project)
    (caller / "native.json").write_text(json.dumps(native), encoding="utf-8")
    cache = PersistentCache(isolated)
    assert cache.put("Example/value", "password", "fixture")
    before = {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    source = cache_recovery.source_key(isolated)
    parent, compartment, _marker = cache_recovery._paths(isolated, source)
    windows = cache_recovery._windows()
    cache_recovery._private_directory(parent, windows)
    cache_recovery._private_directory(compartment, windows)
    run = owned_process.run_caller_owned

    def replace_before_real_child() -> None:
        # Equal port keeps source identity unchanged, but is forbidden in a default.
        document = json.loads((project / ".agent-vault.json").read_text(encoding="utf-8"))
        document["port"] = 19999
        (project / ".agent-vault.json").write_text(json.dumps(document), encoding="utf-8")

    monkeypatch.setattr(owned_process, "run_caller_owned", _before(run, replace_before_real_child))
    with pytest.raises(CacheProtectionError, match="helper failed"):
        cache_recovery._inspect_bounded(isolated, source, "0" * 32)
    assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
