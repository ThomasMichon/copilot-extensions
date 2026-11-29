"""External-only admission uses the actual factory before any construction."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "plugins/agent-index/src/agent_index"


def _load(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    relative: str,
) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SOURCE / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for name in ("agent_index", "agent_index.indexing", "agent_index.sources"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    events: list[tuple[str, dict[str, Any]]] = []

    def construct(*, source: str, **kwargs: Any) -> SimpleNamespace:
        events.append((source, kwargs))
        return SimpleNamespace(source_name=source)

    for name, attributes in (
        ("base", {"FileEntry": object, "SourceConnector": object}),
        ("git_repo", {"GitRepoConnector": construct}),
        ("github", {"GitHubConnector": construct}),
        ("azure_devops", {"AzureDevOpsConnector": construct}),
        (
            "providers",
            {
                "CliSourceConnector": lambda source, manifest: construct(
                    source=source,
                    manifest=manifest,
                )
            },
        ),
    ):
        module = ModuleType("agent_index.sources." + name)
        for key, value in attributes.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    factory = _load(
        monkeypatch,
        "agent_index.sources.provider_factory",
        "sources/provider_factory.py",
    )
    sources = _load(monkeypatch, "agent_index.sources", "sources/__init__.py")
    contract = _load(
        monkeypatch,
        "agent_index.indexing.provider_sources",
        "indexing/provider_sources.py",
    )
    return SimpleNamespace(
        sources=sources,
        factory=factory.ExternalProviderFactory,
        contract=contract,
        construct=construct,
        events=events,
    )


def _source(name: str, **values: object) -> Any:
    fields: dict[str, object] = dict.fromkeys(
        (
            "repo",
            "repo_path",
            "ref",
            "auth_account",
            "auth_gateway",
            "auth_relay",
            "trust_domain",
            "remote_url",
        )
    )
    fields.update(name=name, type="provider", **values)
    return SimpleNamespace(**fields)


@pytest.mark.parametrize("source", ["git", "git:repo", "unknown:repo", "custom:repo"])
def test_external_requirement_refuses_before_factory(
    api: SimpleNamespace,
    source: str,
) -> None:
    api.sources.register_connector("custom", api.construct)
    with pytest.raises(ValueError, match="External provider required"):
        api.sources.get_connector(source, require_provider=True)
    with pytest.raises(ValueError, match="External provider required"):
        api.contract.require_provider_sources([_source(source)])
    assert api.events == []


def test_invalid_requirement_cannot_be_truthy_or_silently_disabled(
    api: SimpleNamespace,
) -> None:
    for requirement in ("false", 0, None):
        with pytest.raises(ValueError, match="require_provider must be a bool"):
            api.sources.get_connector("git", require_provider=requirement)
    assert api.events == []


def test_positive_manifest_factory_preserves_exact_and_hierarchical_identity(
    api: SimpleNamespace,
) -> None:
    manifest = object()
    api.sources.register_connector("example", api.factory(manifest))
    for source in ("example", "example:documents"):
        api.contract.require_provider_sources([_source(source)])
        assert api.events == []
        connector = api.sources.get_connector(
            source,
            **api.contract.connector_kwargs(_source(source)),
        )
        assert connector.source_name == source
        assert api.events.pop() == (source, {"manifest": manifest})
    api.sources.get_connector("git:repo", legacy=True)
    assert api.events == [("git:repo", {"legacy": True})]


@pytest.mark.parametrize(
    "field", ["repo_path", "auth_account", "auth_gateway", "trust_domain"]
)
def test_provider_scope_cannot_silently_discard_builtin_requirements(
    api: SimpleNamespace,
    field: str,
) -> None:
    api.sources.register_connector("example", api.factory(object()))
    with pytest.raises(ValueError, match="built-in path/auth"):
        api.contract.require_provider_sources(
            [_source("example:documents", **{field: "selected"})]
        )
    assert api.events == []


def test_project_checkout_hint_is_metadata_not_a_provider_path_requirement(
    api: SimpleNamespace,
) -> None:
    contributed = {
        "name": "example:documents",
        "type": "provider",
        "_repo_path": "contributing-checkout",
        "_contributed_by": "example-project",
    }
    assert api.contract.configured_repo_path(contributed) is None
    for field in ("repo", "path", "repo_path", "ref", "auth", "trust_domain", "remote"):
        with pytest.raises(ValueError, match="built-in path/auth"):
            api.contract.configured_repo_path({**contributed, field: "selected"})
    assert (
        api.contract.configured_repo_path(
            {
                **contributed,
                "name": "git:local",
                "type": "git",
            }
        )
        == "contributing-checkout"
    )
    assert api.events == []


def test_actual_callable_support_cannot_come_from_another_selection(
    api: SimpleNamespace,
) -> None:
    def selected() -> None:
        pytest.fail("compatibility must not execute a selected callable")

    def worker() -> None:
        pytest.fail("compatibility must not execute a worker")

    setattr(selected, "external_provider_source_versions", (1,))
    setattr(worker, "external_provider_source_versions", (1,))
    api.contract.require_execution(selected, worker)
    for indexer, candidate in (
        (lambda: None, worker),
        (selected, lambda: None),
        (SimpleNamespace(external_provider_source_versions=(1,)), worker),
    ):
        with pytest.raises(RuntimeError, match="external-provider-source-v1"):
            api.contract.require_execution(indexer, candidate)
    for invalid in ((True,), (2,), "1", None):
        setattr(worker, "external_provider_source_versions", invalid)
        with pytest.raises(RuntimeError, match="external-provider-source-v1"):
            api.contract.require_execution(selected, worker)
