"""Source provenance reads must not depend on installation-cell state."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypedDict, cast

import pytest

if TYPE_CHECKING:
    import installation_context as _production


class _PayloadModule(Protocol):
    @property
    def InstallationContextError(self) -> type[Exception]: ...

    def read_json(self, path: str | os.PathLike[str]) -> Any: ...

    def resolve_payload_source(
        self,
        *,
        payload_root: str | os.PathLike[str] | None = None,
        plugin_id: str | None = None,
        copilot_home: str | os.PathLike[str] | None = None,
        project_root: str | os.PathLike[str] | None = None,
        source_descriptor: Mapping[str, Any] | None = None,
        marketplace_key: str | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...

    def resolve_context(
        self,
        *,
        payload_root: str | os.PathLike[str] | None = None,
        plugin_id: str | None = None,
        copilot_home: str | os.PathLike[str] | None = None,
        project_root: str | os.PathLike[str] | None = None,
        durable_home: str | os.PathLike[str] | None = None,
        context: str | os.PathLike[str] | None = None,
        expected_marketplace_id: str | None = None,
        expected_plugin_id: str | None = None,
        expected_payload_root: str | os.PathLike[str] | None = None,
        expected_cell_root: str | os.PathLike[str] | None = None,
        source_descriptor: Mapping[str, Any] | None = None,
        marketplace_key: str | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...


if TYPE_CHECKING:
    _production_api: _PayloadModule = _production


class _ResolveArguments(TypedDict):
    payload_root: Path
    plugin_id: str
    copilot_home: Path
    environment: dict[str, str]


LIB = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.installation_context_smoke


@pytest.fixture
def context_module() -> _PayloadModule:
    spec = importlib.util.spec_from_file_location(
        "payload_source_installation_context", LIB / "installation_context.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return cast(_PayloadModule, module)


def _write_json(path: Path, data: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _installed(tmp_path: Path, descriptor: dict[str, str]) -> tuple[Path, Path]:
    copilot = tmp_path / "home" / ".copilot"
    payload = copilot / "installed-plugins" / "example" / "agent-worktrees"
    payload.mkdir(parents=True)
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"example": {"source": descriptor}}},
    )
    return copilot, payload


def _manifest(root: Path, payload: Path) -> None:
    _write_json(
        root / ".github" / "plugin" / "marketplace.json",
        {
            "name": "example",
            "plugins": [{
                "name": "agent-worktrees",
                "source": payload.relative_to(root).as_posix(),
            }],
        },
    )


def _snapshot(root: Path) -> dict[str, tuple[bool, int, bytes | None]]:
    result: dict[str, tuple[bool, int, bytes | None]] = {}
    for path in [root, *root.rglob("*")]:
        metadata = path.stat()
        result[path.relative_to(root).as_posix()] = (
            path.is_dir(), metadata.st_mtime_ns,
            None if path.is_dir() else path.read_bytes(),
        )
    return result


@pytest.mark.parametrize("descriptor,canonical", [
    ({"source": "github", "repo": "Example/Marketplace.git"}, "github:example/marketplace"),
    ({"source": "git", "url": "https://example.test/plugins.git"}, "git:https://example.test/plugins"),
])
def test_installed_source_without_cell_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    context_module: _PayloadModule,
    descriptor: dict[str, str],
    canonical: str,
) -> None:
    copilot, payload = _installed(tmp_path, descriptor)
    durable = tmp_path / "home" / ".copilot-extensions"
    _write_json(durable / "installation-mode.json", {"invalid": True})
    _write_json(durable / "marketplaces" / "foreign" / "namespace.json", {"invalid": True})
    before = _snapshot(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("a source-only read consulted installation state")

    monkeypatch.setattr(context_module, "_find_existing_source", forbidden)
    original_read = context_module.read_json

    def scoped_read(path: str | os.PathLike[str]) -> Any:
        assert not Path(path).is_relative_to(durable)
        return original_read(path)

    monkeypatch.setattr(context_module, "read_json", scoped_read)
    source = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees",
        copilot_home=copilot,
        environment={"COPILOT_EXTENSIONS_CONTEXT": str(durable / "foreign.json")},
    )
    assert source["source"]["canonical"] == canonical
    assert source["source"]["kind"] == descriptor["source"]
    assert source["sourceFingerprint"].startswith("sha256:")
    assert source["pluginId"] == "agent-worktrees"
    assert source["payloadRoot"] == str(payload.resolve())
    assert source["locator"]["marketplaceKey"] == "example"
    assert set(source) == {
        "source", "sourceFingerprint", "marketplaceId", "pluginId", "payloadRoot", "locator",
    }
    assert _snapshot(tmp_path) == before


def test_directory_source_is_catalog_attributable(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    payload = tmp_path / "plugins" / "agent-worktrees"
    payload.mkdir(parents=True)
    _manifest(tmp_path, payload)
    before = _snapshot(tmp_path)
    source = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees",
        copilot_home=tmp_path / "absent-copilot", environment={},
    )
    assert source["source"]["canonical"] == f"directory:{tmp_path.resolve()}"
    assert source["locator"] == {
        "kind": "directory", "marketplaceRoot": str(tmp_path.resolve()),
    }
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("operation", ["resolve_payload_source", "resolve_context"])
def test_isolated_copilot_home_retains_installed_source(
    tmp_path: Path, context_module: _PayloadModule, operation: str,
) -> None:
    copilot, payload = _installed(
        tmp_path, {"source": "github", "repo": "example/marketplace"},
    )
    environment = {"HOME": str(tmp_path / "account"), "COPILOT_HOME": str(copilot)}
    arguments = {
        "payload_root": payload, "plugin_id": "agent-worktrees",
        "environment": environment,
    }
    if operation == "resolve_context":
        arguments["durable_home"] = tmp_path / "durable"
    before = _snapshot(tmp_path)
    resolve = getattr(context_module, operation)
    source = resolve(**arguments)
    assert source["source"]["canonical"] == "github:example/marketplace"
    assert source["locator"]["copilotHome"] == str(copilot.resolve())
    assert _snapshot(tmp_path) == before

    # Explicit management selection wins over an unrelated or invalid ambient home.
    arguments["copilot_home"] = copilot
    environment["COPILOT_HOME"] = "relative/foreign"
    assert resolve(**arguments) == source
    del arguments["copilot_home"]
    with pytest.raises(context_module.InstallationContextError, match="must be absolute"):
        resolve(**arguments)


def test_explicit_management_source_is_not_an_installation_receipt(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    payload = tmp_path / "payload"
    payload.mkdir()
    source = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees",
        source_descriptor={"source": "github", "repo": "example/marketplace", "ref": "dev"},
        marketplace_key="example", copilot_home=tmp_path / "copilot", environment={},
    )
    assert source["source"]["ref"] == "dev"
    assert source["locator"] is None
    assert not (tmp_path / "copilot").exists()
    assert "installReceipt" not in source
    assert "runtimeRoot" not in source


@pytest.mark.parametrize("failure", [
    "missing-declaration", "conflicting-declaration", "wrong-plugin", "inherited-payload",
    "relative-payload", "unsupported-source", "malformed-settings",
])
def test_source_provenance_failures_do_not_fall_back(
    tmp_path: Path, context_module: _PayloadModule, failure: str,
) -> None:
    copilot, payload = _installed(
        tmp_path, {"source": "github", "repo": "example/marketplace"}
    )
    # An enclosing directory catalog must not rescue invalid installed provenance.
    _manifest(tmp_path, payload)
    arguments: _ResolveArguments = {
        "payload_root": payload, "plugin_id": "agent-worktrees",
        "copilot_home": copilot, "environment": {},
    }
    if failure == "missing-declaration":
        _write_json(copilot / "settings.json", {})
    elif failure == "conflicting-declaration":
        _write_json(copilot / "settings.local.json", {
            "extraKnownMarketplaces": {
                "example": {"source": {"source": "github", "repo": "other/marketplace"}},
            },
        })
    elif failure == "wrong-plugin":
        arguments["plugin_id"] = "agent-index"
    elif failure == "inherited-payload":
        arguments["environment"] = {"COPILOT_PLUGIN_ROOT": str(tmp_path)}
    elif failure == "relative-payload":
        arguments["payload_root"] = Path("relative")
    elif failure == "unsupported-source":
        _write_json(copilot / "settings.json", {
            "extraKnownMarketplaces": {"example": {"source": {"source": "unknown"}}},
        })
    else:
        (copilot / "settings.json").write_text("{", encoding="utf-8")
    before = _snapshot(tmp_path)
    with pytest.raises(context_module.InstallationContextError):
        context_module.resolve_payload_source(**arguments)
    assert _snapshot(tmp_path) == before


def test_context_keeps_cell_ownership_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context_module: _PayloadModule,
) -> None:
    copilot, payload = _installed(
        tmp_path, {"source": "github", "repo": "example/marketplace"}
    )
    arguments: _ResolveArguments = {
        "payload_root": payload, "plugin_id": "agent-worktrees",
        "copilot_home": copilot, "environment": {},
    }
    source = context_module.resolve_payload_source(**arguments)
    calls: list[tuple[Path, str, str, Mapping[str, Any] | None]] = []

    def existing(
        durable: Path,
        fingerprint: str,
        marketplace_id: str,
        locator: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        calls.append((durable, fingerprint, marketplace_id, locator))
        return []

    monkeypatch.setattr(context_module, "_find_existing_source", existing)
    durable = tmp_path / "durable"
    context = context_module.resolve_context(**arguments, durable_home=durable)
    assert {key: context[key] for key in source} == source
    assert calls == [(
        durable, source["sourceFingerprint"], source["marketplaceId"], source["locator"],
    )]
    assert context["operative"] is False
    assert Path(context["installReceipt"]).parts[-3:] == (
        "plugins", "agent-worktrees", "install.json",
    )

    def foreign(*args: object) -> list[dict[str, object]]:
        return [{"sameId": False, "locatorMatch": False, "marketplaceId": "foreign"}]

    monkeypatch.setattr(context_module, "_find_existing_source", foreign)
    with pytest.raises(context_module.InstallationContextError, match="explicit rebind"):
        context_module.resolve_context(**arguments, durable_home=durable)


def test_unknown_payload_never_invents_source(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    payload = tmp_path / "agent-worktrees"
    payload.mkdir()
    _write_json(payload / "plugin.json", {
        "name": "agent-worktrees", "repository": "https://example.test/guess.git",
    })
    with pytest.raises(context_module.InstallationContextError, match="Cannot establish"):
        context_module.resolve_payload_source(
            payload_root=payload, plugin_id="agent-worktrees",
            copilot_home=tmp_path / "copilot", environment={},
        )


def _write_marketplace_manifest(mp_dir: Path) -> None:
    _write_json(
        mp_dir / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "plugins/agent-worktrees"}],
        },
    )
    _write_json(
        mp_dir / "plugins" / "agent-worktrees" / "plugin.json",
        {"name": "agent-worktrees"},
    )


def _setup_promoted_overlay_case(
    tmp_path: Path,
    *,
    key: str = "copilot-extensions",
    use_env: bool = False,
    raw_source: bool = False,
    overlay_rel: str = ".github/copilot/settings.local.json",
    overlay_target: Path | None = None,
) -> tuple[Path, Path, Path, Path, Path, dict[str, str]]:
    home = tmp_path / "home"
    copilot = home / ".copilot"
    durable = home / ".copilot-extensions"
    payload = copilot / "installed-plugins" / key / "agent-worktrees"
    payload.mkdir(parents=True)
    authoritative = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {key: {"source": authoritative}}},
    )
    project = tmp_path / "project"
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {key: {"source": authoritative}}},
    )
    footprint = durable / "local-promoted-footprint"
    persistent_mp = footprint / "marketplace"
    gen_mp = footprint / "generations" / "gen-active" / "marketplace"
    persistent_mp.mkdir(parents=True)
    gen_mp.mkdir(parents=True)
    _write_marketplace_manifest(persistent_mp)
    _write_marketplace_manifest(gen_mp)
    if raw_source:
        (footprint / ".changefiles").mkdir(parents=True)
    _write_json(
        footprint / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "marketplace_dir": "generations/gen-active/marketplace",
            "persistent_marketplace_dir": "marketplace",
        },
    )
    env: dict[str, str] = {"HOME": str(home), "USERPROFILE": str(home)}
    if use_env:
        env["COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"] = str(footprint)
    else:
        _write_json(
            durable / "promoted-footprint-override.json",
            {
                "schema": "copilot-extensions.promoted-footprint-override",
                "version": 1,
                "path": str(footprint),
            },
        )
    target = overlay_target or persistent_mp
    _write_json(
        project / overlay_rel,
        {
            "extraKnownMarketplaces": {
                key: {"source": {"source": "directory", "path": target.as_posix()}},
            }
        },
    )
    return copilot, payload, project, durable, footprint, env


@pytest.mark.parametrize("use_env", [False, True])
def test_verified_promoted_overlay_does_not_conflict_with_authoritative_source(
    tmp_path: Path, context_module: _PayloadModule, use_env: bool,
) -> None:
    copilot, payload, project, _durable, _footprint, env = _setup_promoted_overlay_case(
        tmp_path, use_env=use_env,
    )
    source = context_module.resolve_payload_source(
        payload_root=payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        project_root=project,
        environment=env,
    )
    assert source["source"]["kind"] == "github"
    assert source["source"]["canonical"] == "github:example/copilot-extensions"
    assert source["locator"]["declaredIn"] == ["user", f"project:{project.resolve()}"]


def test_selector_new_main_marketplace_overlay_does_not_conflict_without_explicit_override(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    home = tmp_path / "home"
    copilot = home / ".copilot"
    durable = home / ".copilot-extensions"
    payload = copilot / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    payload.mkdir(parents=True)
    authoritative = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": authoritative}}},
    )
    project = tmp_path / "project"
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": authoritative}}},
    )
    main_mp = durable / "main-marketplace"
    main_mp.mkdir(parents=True)
    _write_marketplace_manifest(main_mp)
    _write_json(
        main_mp / ".github" / "release-pipeline-state.json",
        {
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "a" * 40},
        },
    )
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")
    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": main_mp.as_posix()},
                }
            }
        },
    )
    env = {"HOME": str(home), "USERPROFILE": str(home)}

    source = context_module.resolve_payload_source(
        payload_root=payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        project_root=project,
        environment=env,
    )
    assert source["source"]["kind"] == "github"
    assert source["source"]["canonical"] == "github:example/copilot-extensions"

    # Explicit disable flag suppresses automatic main-marketplace recognition.
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment={**env, "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE": "1"},
        )

    # selector=legacy must still fail closed on the same overlay when no override exists.
    (durable / "install-footprint").write_text("legacy\n", encoding="utf-8")
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )


def test_ledger_owned_prior_generation_overlay_reconciles_while_unowned_refuses(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    prior_mp = (
        tmp_path
        / "home"
        / ".copilot-extensions"
        / "local-promoted-footprint"
        / "generations"
        / "gen-prior"
        / "marketplace"
    )
    prior_mp.mkdir(parents=True)
    _write_marketplace_manifest(prior_mp)
    copilot, payload, project, durable, _footprint, env = _setup_promoted_overlay_case(
        tmp_path, overlay_target=prior_mp,
    )
    # Without a matching ledger record, a non-active generation directory fails closed.
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )
    # With the exact overlay ledger record, the prior generation reconciles cleanly.
    settings_local = (project / ".github" / "copilot" / "settings.local.json").resolve()
    _write_json(
        durable / "agent-worktrees" / "promoted-footprint-overlays.json",
        {
            "schema": "copilot-extensions.promoted-footprint-overlays",
            "version": 1,
            "entries": {
                str(settings_local): {
                    "marketplace": "copilot-extensions",
                    "value": {"source": {"source": "directory", "path": prior_mp.as_posix()}},
                }
            },
        },
    )
    source = context_module.resolve_payload_source(
        payload_root=payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        project_root=project,
        environment=env,
    )
    assert source["source"]["canonical"] == "github:example/copilot-extensions"


@pytest.mark.parametrize("case", [
    "unconfigured",
    "foreign-dir",
    "raw-source",
    "wrong-file",
    "other-key",
])
def test_unverified_directory_overlay_still_fails_closed(
    tmp_path: Path, context_module: _PayloadModule, case: str,
) -> None:
    foreign = tmp_path / "foreign-marketplace"
    foreign.mkdir()
    overlay_rel = (
        ".claude/settings.local.json"
        if case == "wrong-file"
        else ".github/copilot/settings.local.json"
    )
    copilot, payload, project, durable, _footprint, env = _setup_promoted_overlay_case(
        tmp_path,
        key="other-market" if case == "other-key" else "copilot-extensions",
        raw_source=case == "raw-source",
        overlay_rel=overlay_rel,
        overlay_target=foreign if case == "foreign-dir" else None,
    )
    if case == "unconfigured":
        (durable / "promoted-footprint-override.json").unlink()
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )


def test_constant_marketplace_receipt_and_pipeline_state_branches(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    # Branch 1: legacy manifest omitting persistent_marketplace_dir falls back to
    # constant <footprint>/marketplace only when marketplace-manifest.json matches.
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path / "receipt",
    )
    _write_json(
        footprint / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "marketplace_dir": "generations/gen-active/marketplace",
        },
    )
    _write_json(
        footprint / "marketplace-manifest.json",
        {"source_commit": "c" * 40, "source_tree": "b" * 40},
    )
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )
    _write_json(
        footprint / "marketplace-manifest.json",
        {"source_commit": "a" * 40, "source_tree": "b" * 40},
    )
    resolved_receipt = context_module.resolve_payload_source(
        payload_root=payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        project_root=project,
        environment=env,
    )
    assert resolved_receipt["source"]["canonical"] == "github:example/copilot-extensions"

    # Malformed optional marketplace-manifest.json must not discard validated manifest targets.
    copilot_m, payload_m, project_m, _dur_m, footprint_m, env_m = _setup_promoted_overlay_case(
        tmp_path / "malformed-receipt",
    )
    (footprint_m / "marketplace-manifest.json").write_text("{", encoding="utf-8")
    resolved_malformed = context_module.resolve_payload_source(
        payload_root=payload_m,
        plugin_id="agent-worktrees",
        copilot_home=copilot_m,
        project_root=project_m,
        environment=env_m,
    )
    assert resolved_malformed["source"]["canonical"] == "github:example/copilot-extensions"

    # Branch 2: promoted checkout validated via .github/release-pipeline-state.json.
    p_root = tmp_path / "pipeline"
    p_home = p_root / "home"
    p_copilot = p_home / ".copilot"
    p_durable = p_home / ".copilot-extensions"
    p_payload = p_copilot / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    p_payload.mkdir(parents=True)
    auth = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        p_copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": auth}}},
    )
    p_project = p_root / "project"
    p_checkout = p_durable / "promoted-checkout"
    p_checkout.mkdir(parents=True)
    _write_marketplace_manifest(p_checkout)
    _write_json(
        p_durable / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(p_checkout),
        },
    )
    _write_json(
        p_project / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": p_checkout.as_posix()},
                }
            }
        },
    )
    p_env = {"HOME": str(p_home), "USERPROFILE": str(p_home)}
    _write_json(
        p_checkout / ".github" / "release-pipeline-state.json",
        {
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "not-a-sha"},
        },
    )
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=p_payload,
            plugin_id="agent-worktrees",
            copilot_home=p_copilot,
            project_root=p_project,
            environment=p_env,
        )
    _write_json(
        p_checkout / ".github" / "release-pipeline-state.json",
        {
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "d" * 40},
        },
    )
    resolved_pipeline = context_module.resolve_payload_source(
        payload_root=p_payload,
        plugin_id="agent-worktrees",
        copilot_home=p_copilot,
        project_root=p_project,
        environment=p_env,
    )
    assert resolved_pipeline["source"]["canonical"] == "github:example/copilot-extensions"


def test_symlink_alias_to_valid_promoted_marketplace_fails_closed(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path,
    )
    alias = tmp_path / "marketplace-alias"
    target = footprint / "marketplace"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("symlinks unavailable in test environment")
        import subprocess

        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip("symlinks and junctions unavailable in test environment")

    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": alias.as_posix()},
                }
            }
        },
    )
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )


def test_changefiles_in_marketplace_or_linked_github_parent_fail_closed(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    # .changefiles inside the declared marketplace or generation ancestor must fail closed.
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path / "mp-changefiles",
    )
    (footprint / "marketplace" / ".changefiles").mkdir(parents=True)
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )

    # Linked <footprint>/.github parent for release-pipeline-state.json must fail closed.
    p_root = tmp_path / "linked-gh"
    p_home = p_root / "home"
    p_copilot = p_home / ".copilot"
    p_durable = p_home / ".copilot-extensions"
    p_payload = p_copilot / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    p_payload.mkdir(parents=True)
    auth = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        p_copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": auth}}},
    )
    p_project = p_root / "project"
    p_checkout = p_durable / "promoted-checkout"
    p_checkout.mkdir(parents=True)
    external_gh = p_root / "external-github"
    _write_json(
        external_gh / "release-pipeline-state.json",
        {
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "d" * 40},
        },
    )
    gh_link = p_checkout / ".github"
    linked = False
    try:
        gh_link.symlink_to(external_gh, target_is_directory=True)
        linked = True
    except OSError:
        if os.name == "nt":
            import subprocess

            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(gh_link), str(external_gh)],
                capture_output=True,
                text=True,
                check=False,
            )
            linked = proc.returncode == 0
    if not linked:
        pytest.skip("symlinks and junctions unavailable in test environment")
    _write_json(
        p_durable / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(p_checkout),
        },
    )
    _write_json(
        p_project / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": p_checkout.as_posix()},
                }
            }
        },
    )
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=p_payload,
            plugin_id="agent-worktrees",
            copilot_home=p_copilot,
            project_root=p_project,
            environment={"HOME": str(p_home), "USERPROFILE": str(p_home)},
        )


def test_in_progress_marker_and_ancestor_alias_fail_closed(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    # Interrupted promotion marker (.local-promotion-in-progress.json) must fail closed.
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path / "in-progress",
    )
    (footprint / ".local-promotion-in-progress.json").write_text("{}", encoding="utf-8")
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )

    # Ancestor symlink/junction (/alias/local-promoted-footprint/marketplace) must fail closed.
    copilot2, payload2, project2, durable2, _footprint2, env2 = _setup_promoted_overlay_case(
        tmp_path / "ancestor-alias",
    )
    alias_parent = tmp_path / "durable-alias"
    linked = False
    try:
        alias_parent.symlink_to(durable2, target_is_directory=True)
        linked = True
    except OSError:
        if os.name == "nt":
            import subprocess

            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(alias_parent), str(durable2)],
                capture_output=True,
                text=True,
                check=False,
            )
            linked = proc.returncode == 0
    if not linked:
        pytest.skip("symlinks and junctions unavailable in test environment")
    aliased_mp = alias_parent / "local-promoted-footprint" / "marketplace"
    _write_json(
        project2 / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": aliased_mp.as_posix()},
                }
            }
        },
    )
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload2,
            plugin_id="agent-worktrees",
            copilot_home=copilot2,
            project_root=project2,
            environment=env2,
        )


def test_empty_marketplace_linked_manifest_and_override_alias_fail_closed(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    # 1. Empty marketplace directory (no marketplace.json) fails closed.
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path / "empty-mp",
    )
    (footprint / "marketplace" / ".github" / "plugin" / "marketplace.json").unlink()
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )

    # 2. Both override AND declaration pointing through a linked ancestor must fail closed.
    copilot2, payload2, project2, durable2, _fp2, env2 = _setup_promoted_overlay_case(
        tmp_path / "both-alias",
    )
    alias_parent = tmp_path / "both-alias-link"
    linked = False
    try:
        alias_parent.symlink_to(durable2, target_is_directory=True)
        linked = True
    except OSError:
        if os.name == "nt":
            import subprocess

            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(alias_parent), str(durable2)],
                capture_output=True,
                text=True,
                check=False,
            )
            linked = proc.returncode == 0
    if linked:
        aliased_fp = alias_parent / "local-promoted-footprint"
        _write_json(
            durable2 / "promoted-footprint-override.json",
            {
                "schema": "copilot-extensions.promoted-footprint-override",
                "version": 1,
                "path": str(aliased_fp),
            },
        )
        _write_json(
            project2 / ".github" / "copilot" / "settings.local.json",
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {
                        "source": {
                            "source": "directory",
                            "path": (aliased_fp / "marketplace").as_posix(),
                        },
                    }
                }
            },
        )
        with pytest.raises(
            context_module.InstallationContextError, match="Conflicting declarations",
        ):
            context_module.resolve_payload_source(
                payload_root=payload2,
                plugin_id="agent-worktrees",
                copilot_home=copilot2,
                project_root=project2,
                environment=env2,
            )

    # 3. Symlinked promoted-footprint.json must not fall through to release-pipeline-state.json.
    copilot3, payload3, project3, _durable3, footprint3, env3 = _setup_promoted_overlay_case(
        tmp_path / "linked-manifest",
    )
    _write_marketplace_manifest(footprint3)
    _write_json(
        footprint3 / ".github" / "release-pipeline-state.json",
        {
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "e" * 40},
        },
    )
    _write_json(
        project3 / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": footprint3.as_posix()},
                }
            }
        },
    )
    manifest_file = footprint3 / "promoted-footprint.json"
    real_manifest = tmp_path / "real-manifest.json"
    real_manifest.write_text(manifest_file.read_text(encoding="utf-8"), encoding="utf-8")
    manifest_file.unlink()
    try:
        manifest_file.symlink_to(real_manifest)
    except OSError:
        return
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload3,
            plugin_id="agent-worktrees",
            copilot_home=copilot3,
            project_root=project3,
            environment=env3,
        )


def test_linked_plugin_dir_and_missing_active_marketplace_with_ledger_fail_closed(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    # 1. Symlinked/junctioned plugin directory pointing outside footprint fails closed.
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path / "linked-plugin",
    )
    external_plugin = tmp_path / "external-plugin"
    _write_json(external_plugin / "plugin.json", {"name": "agent-worktrees"})
    plugin_path = footprint / "marketplace" / "plugins" / "agent-worktrees"
    (plugin_path / "plugin.json").unlink()
    plugin_path.rmdir()
    linked = False
    try:
        plugin_path.symlink_to(external_plugin, target_is_directory=True)
        linked = True
    except OSError:
        if os.name == "nt":
            import subprocess

            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(plugin_path), str(external_plugin)],
                capture_output=True,
                text=True,
                check=False,
            )
            linked = proc.returncode == 0
    if linked:
        with pytest.raises(
            context_module.InstallationContextError, match="Conflicting declarations",
        ):
            context_module.resolve_payload_source(
                payload_root=payload,
                plugin_id="agent-worktrees",
                copilot_home=copilot,
                project_root=project,
                environment=env,
            )

    # 2. Missing active marketplace.json rejects even a ledger-owned prior generation.
    prior_mp = (
        tmp_path
        / "no-active"
        / "home"
        / ".copilot-extensions"
        / "local-promoted-footprint"
        / "generations"
        / "gen-prior"
        / "marketplace"
    )
    prior_mp.mkdir(parents=True)
    _write_marketplace_manifest(prior_mp)
    copilot2, payload2, project2, durable2, footprint2, env2 = _setup_promoted_overlay_case(
        tmp_path / "no-active", overlay_target=prior_mp,
    )
    settings_local = (project2 / ".github" / "copilot" / "settings.local.json").resolve()
    _write_json(
        durable2 / "agent-worktrees" / "promoted-footprint-overlays.json",
        {
            "schema": "copilot-extensions.promoted-footprint-overlays",
            "version": 1,
            "entries": {
                str(settings_local): {
                    "marketplace": "copilot-extensions",
                    "value": {"source": {"source": "directory", "path": prior_mp.as_posix()}},
                }
            },
        },
    )
    (footprint2 / "marketplace" / ".github" / "plugin" / "marketplace.json").unlink()
    active_gen_mp = footprint2 / "generations" / "gen-active" / "marketplace"
    (active_gen_mp / ".github" / "plugin" / "marketplace.json").unlink()
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload2,
            plugin_id="agent-worktrees",
            copilot_home=copilot2,
            project_root=project2,
            environment=env2,
        )


@pytest.mark.parametrize(
    "bad_field",
    ["missing-marketplace-dir", "bad-generation-dir", "newline-source"],
)
def test_invalid_manifest_fields_and_newline_source_fail_closed(
    tmp_path: Path, context_module: _PayloadModule, bad_field: str,
) -> None:
    copilot, payload, project, _durable, footprint, env = _setup_promoted_overlay_case(
        tmp_path / bad_field,
    )
    if bad_field == "missing-marketplace-dir":
        _write_json(
            footprint / "promoted-footprint.json",
            {
                "schema": "copilot-extensions.promoted-footprint",
                "version": 1,
                "kind": "local-promotion",
                "source_commit": "a" * 40,
                "source_tree": "b" * 40,
                "persistent_marketplace_dir": "marketplace",
            },
        )
    elif bad_field == "bad-generation-dir":
        _write_json(
            footprint / "promoted-footprint.json",
            {
                "schema": "copilot-extensions.promoted-footprint",
                "version": 1,
                "kind": "local-promotion",
                "source_commit": "a" * 40,
                "source_tree": "b" * 40,
                "generation_dir": "generations/does-not-exist",
                "marketplace_dir": "generations/gen-active/marketplace",
                "persistent_marketplace_dir": "marketplace",
            },
        )
    else:
        _write_json(
            footprint / "marketplace" / ".github" / "plugin" / "marketplace.json",
            {
                "name": "copilot-extensions",
                "plugins": [
                    {
                        "name": "agent-worktrees",
                        "source": "plugins/agent-worktrees\n/../../outside",
                    }
                ],
            },
        )
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload,
            plugin_id="agent-worktrees",
            copilot_home=copilot,
            project_root=project,
            environment=env,
        )
