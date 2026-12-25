"""The real isolated inspector retains its caller's selected configuration."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import ParamSpec, TypeVar

import pytest

from agent_vault import cache_recovery, config, configuration_scope, extensions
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


@pytest.mark.parametrize("inspection", ["selected", "source-less", "pinned"])
@pytest.mark.parametrize("replacement", ["protected-field", "removed"])
def test_real_inspector_revalidates_native_default_provenance(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    inspection: str,
    replacement: str,
) -> None:
    from agent_procutil import owned_process

    project, caller = _selection(isolated, monkeypatch)
    (caller / ".agent-vault.json").unlink()
    native = json.loads((caller / "native.json").read_text(encoding="utf-8"))
    native["default_configuration_root"] = str(project)
    (caller / "native.json").write_text(json.dumps(native), encoding="utf-8")
    if inspection == "pinned":
        monkeypatch.setenv(
            config.PINNED_CONTEXT_ENV,
            json.dumps(
                {
                    "version": 1,
                    "kpdb": str(isolated.parent / "selected.kdbx"),
                    "group": "Selected",
                    "vault_name": "selected",
                    "port": 19999,
                }
            ),
        )
    with (
        use_configuration_root(str(project), native_default=True)
        if inspection == "pinned"
        else contextlib.nullcontext()
    ):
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
            path = project / ".agent-vault.json"
            if replacement == "removed":
                path.unlink()
            else:
                # Equal port keeps source identity unchanged, but is forbidden in a default.
                document = json.loads(path.read_text(encoding="utf-8"))
                document["port"] = 19999
                path.write_text(json.dumps(document), encoding="utf-8")

        monkeypatch.setattr(
            owned_process, "run_caller_owned", _before(run, replace_before_real_child)
        )
        with pytest.raises(CacheProtectionError, match="helper failed"):
            cache_recovery._inspect_bounded(
                isolated,
                None if inspection == "source-less" else source,
                None if inspection == "source-less" else "0" * 32,
            )
    assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}


def test_real_inspector_preserves_unscoped_extension_selection(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = isolated.parent
    (caller / "recovery_provider.py").write_text(
        "from pathlib import Path\n"
        "def contribute(root):\n"
        "    name = 'example' if root is None else 'decoy'\n"
        "    return {'kpdb': str(Path(__file__).with_name(name + '.kdbx')), 'group': name}\n"
        "def register(registry):\n"
        "    registry.register_config_source(contribute)\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("KPDB")
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.syspath_prepend(str(caller))
    monkeypatch.setenv("AGENT_VAULT_EXTENSIONS", "recovery_provider")
    monkeypatch.setattr(extensions, "_REGISTRY", None)
    monkeypatch.setattr(
        cache_recovery,
        "_HELPER_BOOTSTRAP",
        f"import sys;sys.path.insert(0,{str(caller)!r});" + cache_recovery._HELPER_BOOTSTRAP,
    )
    assert config.configuration_selection(strict=True) == (None, False)
    assert config.resolve_context(strict=True).group == "example"
    cache = PersistentCache(isolated)
    assert cache.put("Example/value", "password", "fixture")
    before = {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    assert cache.prepare() == {"state": "ready"}
    assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    assert Path.cwd() == caller


def test_helper_refuses_native_default_without_a_selected_root(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = {
        "base": str(isolated),
        "source": None,
        "snapshot": None,
        "coordinate": False,
        "configuration_root": None,
        "native_default": True,
    }
    monkeypatch.setattr(
        sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode())),
    )
    assert cache_recovery._main() == 1


@pytest.fixture
def pinned_cache(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> PersistentCache:
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setenv(
        config.PINNED_CONTEXT_ENV,
        json.dumps(
            {
                "version": 1,
                "kpdb": str(isolated.parent / "example.kdbx"),
                "group": "",
                "vault_name": "",
                "port": 19999,
            }
        ),
    )
    cache = PersistentCache(isolated)
    assert cache.put("Example/value", "password", "fixture")
    return cache


@pytest.mark.parametrize("native", ["malformed", "removed-default"])
def test_real_pinned_inspector_ignores_unrelated_native_defaults(
    pinned_cache: PersistentCache,
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    native: str,
) -> None:
    path = isolated.parent / "unrelated.json"
    path.write_text(
        "{"
        if native == "malformed"
        else json.dumps({"default_configuration_root": str(isolated.parent / "removed")}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(path))
    before = {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    assert pinned_cache.prepare() == {"state": "ready"}
    assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}


@pytest.mark.parametrize("selection", ["invocation", "resident"])
def test_real_pinned_inspector_still_validates_explicit_roots(
    pinned_cache: PersistentCache,
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    missing = str(isolated.parent / "removed-project")
    if selection == "resident":
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", missing)
    with (
        use_configuration_root(missing) if selection == "invocation" else contextlib.nullcontext()
    ):
        with pytest.raises(CacheProtectionError, match="helper failed"):
            pinned_cache.prepare()


@pytest.mark.parametrize("selection", ["invocation", "resident", "native-default"])
def test_default_policy_is_read_only_inside_real_helper(
    pinned_cache: PersistentCache,
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    project = isolated.parent / "selected-project"
    project.mkdir()
    (project / ".agent-vault.json").write_text('{"enabled":true}', encoding="utf-8")
    native = isolated.parent / "native.json"
    native.write_text(json.dumps({"default_configuration_root": str(project)}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    if selection == "native-default":
        monkeypatch.delenv(config.PINNED_CONTEXT_ENV)
    if selection == "resident":
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", str(project))
        monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", True)

    def no_parent_policy_read(*args: object, **kwargs: object) -> None:
        pytest.fail("native policy was read outside the helper budget")

    monkeypatch.setattr(config, "configuration_selection", no_parent_policy_read)
    with (
        use_configuration_root(str(project), native_default=True)
        if selection == "invocation"
        else contextlib.nullcontext()
    ):
        if selection == "native-default":
            assert cache_recovery._inspect_bounded(isolated, None, None) == {"state": "compatible"}
        else:
            assert pinned_cache.prepare() == {"state": "ready"}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO required")
@pytest.mark.parametrize("selection", ["invocation", "resident", "native-default"])
def test_real_default_fifo_stays_inside_helper_budget(
    pinned_cache: PersistentCache,
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    project = isolated.parent / "selected-project"
    project.mkdir()
    (project / ".agent-vault.json").write_text('{"enabled":true}', encoding="utf-8")
    native = isolated.parent / "native.fifo"
    if selection == "native-default":
        from agent_procutil import owned_process

        native.write_text(
            json.dumps({"default_configuration_root": str(project)}), encoding="utf-8"
        )
        run = owned_process.run_caller_owned

        def replace_before_real_child() -> None:
            native.unlink()
            getattr(os, "mkfifo")(native)

        monkeypatch.setattr(
            owned_process, "run_caller_owned", _before(run, replace_before_real_child)
        )
    else:
        getattr(os, "mkfifo")(native)
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    if selection == "native-default":
        monkeypatch.delenv(config.PINNED_CONTEXT_ENV)
    if selection == "resident":
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", str(project))
        monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", True)
    before = {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    with (
        use_configuration_root(str(project), native_default=True)
        if selection == "invocation"
        else contextlib.nullcontext()
    ):
        with pytest.raises(CacheProtectionError, match="policy.*timed out"):
            pinned_cache.prepare()
    assert cache_recovery.selected_cache(isolated) == (isolated, None)
    assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}


@pytest.mark.parametrize("selection", ["invocation", "resident", "native-default"])
def test_blocked_policy_never_selects_empty_recovery(
    pinned_cache: PersistentCache,
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    project = isolated.parent / "selected-project"
    project.mkdir()
    (project / ".agent-vault.json").write_text('{"enabled":true}', encoding="utf-8")
    native = isolated.parent / "native.json"
    native.write_text(json.dumps({"default_configuration_root": str(project)}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    if selection == "native-default":
        monkeypatch.delenv(config.PINNED_CONTEXT_ENV)
    if selection == "resident":
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", str(project))
        monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", True)
    entered = isolated.parent / "policy-entered"
    (isolated.parent / "blocked_policy.py").write_text(
        "import time\n"
        "from pathlib import Path\n"
        "from agent_vault import config\n"
        "def blocked(*args, **kwargs):\n"
        "    Path(__file__).with_name('policy-entered').write_text('entered')\n"
        "    time.sleep(60)\n"
        "config.configuration_selection = blocked\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cache_recovery,
        "_HELPER_BOOTSTRAP",
        f"import sys;sys.path.insert(0,{str(isolated.parent)!r});"
        + cache_recovery._HELPER_BOOTSTRAP.replace(
            "import runpy;", "import blocked_policy;import runpy;"
        ),
    )
    before = {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
    with (
        use_configuration_root(str(project), native_default=True)
        if selection == "invocation"
        else contextlib.nullcontext()
    ):
        with pytest.raises(CacheProtectionError, match="policy.*timed out"):
            pinned_cache.prepare()
        assert pinned_cache.get("Example/value", readonly=True) == "fixture"
    assert entered.exists()
    assert cache_recovery.selected_cache(isolated) == (isolated, None)
    assert before == {name: (isolated / name).read_bytes() for name in cache_recovery.FILES}
