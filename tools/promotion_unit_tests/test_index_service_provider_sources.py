"""Strict provider configuration and unsupported-runtime refusal without actors."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "services/index/src/agent_index_service"


class _CleanupPending(subprocess.SubprocessError):
    pass


class _OutputLimit(subprocess.SubprocessError):
    pass


def _load(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    path: Path,
) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    package = ModuleType("agent_index_service")
    package.__path__ = []
    setattr(package, "__version__", "fixture-build")
    monkeypatch.setitem(sys.modules, package.__name__, package)
    config = _load(monkeypatch, "agent_index_service.config", SOURCE / "config.py")
    composition = _load(
        monkeypatch,
        "agent_index_service.composition",
        SOURCE / "composition.py",
    )
    cli = _load(monkeypatch, "agent_index_service.__main__", SOURCE / "__main__.py")
    contract = _load(
        monkeypatch,
        "fixture_provider_contract",
        ROOT / "plugins/agent-index/src/agent_index/indexing/provider_sources.py",
    )
    return SimpleNamespace(
        config=config, composition=composition, cli=cli, contract=contract
    )


def _host(api: SimpleNamespace, source: dict[str, Any]) -> Any:
    root = Path("fixture")
    return api.config.HostConfig(
        config_file=root / "host.yaml",
        home=root / "home",
        data=root / "data",
        routing=root / "routing",
        sources=(source,),
    )


def test_provider_form_and_legacy_source_projection(api: SimpleNamespace) -> None:
    declared = {"name": "example:documents", "type": "provider"}
    selected = _host(api, api.config._source(declared, 0))
    assert selected.requires_provider_sources
    projected = json.loads(
        base64.urlsafe_b64decode(
            selected.core_environment()["AGENT_INDEX_CONFIG_DATA_B64"],
        )
    )
    assert projected["corpus"]["sources"] == [declared]
    legacy = {"name": "github:example/project", "auth": {"account": "selected"}}
    old = _host(api, api.config._source(legacy, 0))
    assert not old.requires_provider_sources
    assert old.sources == (
        {
            "name": legacy["name"],
            "type": "github",
            "auth": legacy["auth"],
        },
    )
    assert not _host(api, {"name": "git:legacy"}).requires_provider_sources


def test_provider_name_cannot_select_all_tasks(api: SimpleNamespace) -> None:
    with pytest.raises(
        api.config.ConfigurationError, match="reserved for unfiltered indexing"
    ):
        api.config._source({"name": "all", "type": "provider"}, 0)
    assert api.config._source({"name": "all:documents", "type": "provider"}, 0) == {
        "name": "all:documents",
        "type": "provider",
    }


def test_busy_admission_cannot_settle_or_replace_its_owner(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[float] = []
    pending = SimpleNamespace(
        retry_cleanup=lambda *, deadline: attempts.append(deadline),
    )
    api.composition._runtime_lookup_cleanup = pending
    with monkeypatch.context() as patch:
        patch.setattr(
            api.composition,
            "_runtime_admission_lock",
            SimpleNamespace(
                acquire=lambda **kw: False,
                release=lambda: pytest.fail("unowned admission released"),
            ),
        )
        with pytest.raises(
            api.composition.NativeRuntimeUnavailable, match="already in progress"
        ):
            api.composition._settle_runtime_lookup()
        assert api.composition._runtime_lookup_cleanup is pending
        assert not attempts
    api.composition._settle_runtime_lookup()
    assert len(attempts) == 1
    assert api.composition._runtime_lookup_cleanup is None


@pytest.mark.parametrize("redirected", ["stdout", "stderr", "both", "neither"])
def test_fresh_engine_import_preserves_caller_stdio(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    redirected: str,
) -> None:
    events: list[tuple[str, str]] = []

    def stdout_encoding(*, encoding: str) -> None:
        events.append(("stdout", encoding))

    def stderr_encoding(*, encoding: str) -> None:
        events.append(("stderr", encoding))

    for name in (
        "agent_procutil",
        "agent_index",
        "agent_index.indexing",
        "agent_index.store",
    ):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, attributes in (
        ("agent_procutil.owned_process", {"OwnedCleanupError": _CleanupPending}),
        ("agent_index.store.source_layout", {"selected_layout": lambda *_a: None}),
        (
            "agent_index.indexing.work_counts",
            {
                "current_counts": lambda: None,
                "measure_reindex": lambda fn: fn,
            },
        ),
        ("agent_index.indexing.source_ownership", {"own_reindex": lambda fn: fn}),
        (
            "agent_index.indexing.prepared_application",
            {
                "publish_prepared_manifest": lambda *_a, **_kw: None,
            },
        ),
    ):
        dependency = ModuleType(name)
        for key, value in attributes.items():
            setattr(dependency, key, value)
        monkeypatch.setitem(sys.modules, name, dependency)
    monkeypatch.setitem(
        sys.modules, "agent_index.indexing.provider_sources", api.contract
    )
    setattr(sys.modules["agent_index.indexing"], "provider_sources", api.contract)
    out = (
        io.StringIO()
        if redirected in {"stdout", "both"}
        else SimpleNamespace(reconfigure=stdout_encoding)
    )
    err = (
        io.StringIO()
        if redirected in {"stderr", "both"}
        else SimpleNamespace(reconfigure=stderr_encoding)
    )
    _load(
        monkeypatch,
        "agent_index.stdio",
        ROOT / "plugins/agent-index/src/agent_index/stdio.py",
    )
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", out)
        patch.setattr(sys, "stderr", err)
        _load(
            monkeypatch,
            "agent_index.indexing.engine",
            ROOT / "plugins/agent-index/src/agent_index/indexing/engine.py",
        )
        assert sys.stdout is out and sys.stderr is err
    expected = []
    if redirected not in {"stdout", "both"}:
        expected.append(("stdout", "utf-8"))
    if redirected not in {"stderr", "both"}:
        expected.append(("stderr", "utf-8"))
    assert events == expected


@pytest.mark.parametrize(
    "field",
    ["type-missing", "path", "ref", "auth", "trust_domain", "remote", "unknown"],
)
def test_provider_form_requires_explicit_kind_and_own_keys(
    api: SimpleNamespace,
    field: str,
) -> None:
    source = {"name": "provider:documents", "type": "provider"}
    if field == "type-missing":
        source.pop("type")
    else:
        source[field] = "not-accepted"
    with pytest.raises(api.config.ConfigurationError):
        api.config._source(source, 0)


def test_required_runtime_uses_actual_callables_and_handles_rollback(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def indexer() -> None:
        pytest.fail("compatibility executed the indexer")

    def worker() -> None:
        pytest.fail("compatibility executed the worker")

    setattr(indexer, "external_provider_source_versions", (1,))
    setattr(worker, "external_provider_source_versions", (1,))
    core = ModuleType("selected_core")
    modules: dict[str, Any] = {
        "agent_index.config": SimpleNamespace(
            SOURCE_MODE_ENV="AGENT_INDEX_SOURCE_MODE"
        ),
        "agent_index.indexing.provider_sources": api.contract,
        "agent_index.indexing.engine": SimpleNamespace(run_reindex=indexer),
        "agent_index.indexing.worker": SimpleNamespace(
            run_worker=worker,
            external_provider_source_versions=(1,),
        ),
        "agent_index.__main__": core,
    }

    def selected(name: str) -> Any:
        if name == "agent_index.indexing.provider_sources" and name not in modules:
            raise ModuleNotFoundError("prior core has no provider contract", name=name)
        assert name in modules, f"unnecessary native import: {name}"
        return modules[name]

    monkeypatch.setattr(
        api.composition, "importlib", SimpleNamespace(import_module=selected)
    )
    assert api.composition.load_core(provider_sources=True) is core
    setattr(worker, "external_provider_source_versions", ())
    with pytest.raises(
        api.composition.NativeRuntimeUnavailable, match="external-provider-source-v1"
    ):
        api.composition.load_core(native=True, provider_sources=True)
    assert api.composition.load_core() is core
    modules.pop("agent_index.indexing.provider_sources")
    with pytest.raises(
        api.composition.NativeRuntimeUnavailable, match="external-provider-source-v1"
    ):
        api.composition.load_core(native=True, provider_sources=True)
    assert api.composition.load_core() is core


@pytest.mark.parametrize("verb", ["serve", "start", "deploy"])
def test_unsupported_provider_runtime_refuses_before_owned_effects(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _host(api, {"name": "example:documents", "type": "provider"})
    monkeypatch.setattr(api.cli, "load_config", lambda _path: config)
    probes: list[bool] = []

    def unsupported(*, provider_sources: bool = False) -> None:
        probes.append(provider_sources)
        raise api.composition.NativeRuntimeUnavailable(
            "external-provider-source-v1 unavailable"
        )

    monkeypatch.setattr(api.composition, "require_installed_core", unsupported)
    monkeypatch.setattr(
        api.composition,
        "load_core",
        lambda **kw: pytest.fail("native runtime loaded"),
    )
    daemon = ModuleType("agent_procutil.daemon_instances")
    setattr(
        daemon,
        "admit_daemon_instance",
        lambda *a, **kw: pytest.fail("instance admitted"),
    )
    monkeypatch.setitem(sys.modules, daemon.__name__, daemon)
    assert api.cli.main([verb, "--config", "fixture.yaml"]) == 2
    assert probes == [True]
    assert "external-provider-source-v1" in capsys.readouterr().err


@pytest.mark.parametrize("verb", ["serve", "start", "deploy"])
@pytest.mark.parametrize("failure", ["timeout", "output-limit"])
def test_settled_lookup_failure_refuses_before_isolated_probe(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verb: str,
    failure: str,
) -> None:
    config = _host(api, {"name": "example:documents", "type": "provider"})
    monkeypatch.setattr(api.cli, "load_config", lambda _path: config)
    monkeypatch.setattr(api.composition, "load_core", lambda **kw: None)
    original = (
        subprocess.TimeoutExpired("worker-lookup", 10)
        if failure == "timeout"
        else _OutputLimit("bounded output exceeded")
    )

    def failed(*args: Any, **kwargs: Any) -> str:
        raise original

    package = ModuleType("agent_procutil")
    package.__path__ = []
    setattr(package, "no_window_kwargs", lambda: {})
    managed = ModuleType("agent_procutil.managed_python")
    setattr(managed, "resolve_runtime_python", failed)
    owned = ModuleType("agent_procutil.owned_process")
    setattr(owned, "OwnedCleanupError", _CleanupPending)
    setattr(owned, "OutputLimitExceeded", _OutputLimit)
    core = ModuleType("agent_index")
    core.__file__ = "fixture-core"
    for module in (package, managed, owned, core):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("isolated probe started"),
    )
    assert api.cli.main([verb, "--config", "fixture.yaml"]) == 2
    output = capsys.readouterr()
    assert "worker runtime lookup failed" in output.err
    assert "Traceback" not in output.err
    assert not output.out
