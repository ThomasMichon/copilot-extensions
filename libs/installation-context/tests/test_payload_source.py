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

    # Manager-owned global ~/.copilot/settings.json stamp to main-marketplace (backed by the
    # rollback ledger) also does not conflict with committed upstream GitHub declarations when
    # install-footprint=new; without a matching ledger entry it keeps its directory identity.
    stamped_global = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": stamped_global}},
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
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": False,
                    "prior_value": None,
                    "stamped_value": stamped_global,
                    "pending": False,
                }
            },
        },
    )
    global_source = context_module.resolve_payload_source(
        payload_root=payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        project_root=project,
        environment=env,
    )
    assert global_source["source"]["kind"] == "github"
    assert global_source["source"]["canonical"] == "github:example/copilot-extensions"
    (durable / "agent-worktrees" / "promoted-user-marketplace.json").unlink()

    # An arbitrary global directory fork outside main-marketplace STILL conflicts.
    other_fork = tmp_path / "other-fork"
    other_fork.mkdir()
    _write_json(
        copilot / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": other_fork.as_posix()},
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
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": authoritative}}},
    )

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


def _find_posix_bash() -> str | None:
    if os.name == "nt":
        return None
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None:
        return None
    ver = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", 'printf "%s.%s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'],
        capture_output=True, text=True, check=False, timeout=5,
    )
    if ver.returncode != 0:
        return None
    try:
        major, minor = (int(p) for p in ver.stdout.split(".", 1))
    except ValueError:
        return None
    return bash if (major, minor) >= (4, 4) else None


def _run_resolve_entrypoints(
    *,
    payload: Path,
    copilot: Path,
    durable: Path,
    project: Path | None,
    env: Mapping[str, str],
) -> list[tuple[str, int, str, str]]:
    import subprocess

    base_args = [
        "resolve",
        "--payload-root", str(payload),
        "--plugin-id", "agent-worktrees",
        "--copilot-home", str(copilot),
        "--durable-home", str(durable),
    ]
    if project is not None:
        base_args.extend(["--project-root", str(project)])
    runners: list[tuple[str, list[str]]] = [
        ("python", [sys.executable, str(LIB / "installation_context.py"), *base_args]),
    ]
    bash = _find_posix_bash()
    if bash is not None:
        runners.append(("posix", [bash, str(LIB / "installation-context.sh"), *base_args]))
    child_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("COPILOT_EXTENSIONS_") and k != "COPILOT_PLUGIN_ROOT"
    }
    child_env.update(env)
    outcomes: list[tuple[str, int, str, str]] = []
    for name, argv in runners:
        proc = subprocess.run(
            argv, env=child_env, capture_output=True, text=True, encoding="utf-8",
            check=False, timeout=30,
        )
        outcomes.append((name, proc.returncode, proc.stdout, proc.stderr))
    return outcomes


def _seed_standing_main_fixture(
    root: Path,
) -> tuple[Path, Path, Path, Path, Path, dict[str, str]]:
    home = root / "home"
    copilot = home / ".copilot"
    durable = home / ".copilot-extensions"
    payload = copilot / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    payload.mkdir(parents=True)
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
    project = root / "project"
    env = {"HOME": str(home), "USERPROFILE": str(home)}
    return copilot, payload, project, durable, main_mp, env


def test_verified_standing_main_stamp_preserves_logical_upstream_identity_with_and_without_checkout(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    upstream = {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": upstream}}},
    )
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": upstream}}},
    )
    before_no_checkout = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot, environment=env,
    )
    before_with_checkout = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot,
        project_root=project, environment=env,
    )
    assert before_no_checkout["sourceFingerprint"] == before_with_checkout["sourceFingerprint"]
    assert before_no_checkout["marketplaceId"] == before_with_checkout["marketplaceId"]

    # Without a matching ledger entry, a manually configured main-marketplace directory in
    # settings.json keeps its directory identity (never silently relabeled as GitHub).
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": stamped}},
    )
    manual_resolved = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot,
        project_root=None, environment=env,
    )
    assert manual_resolved["source"]["kind"] == "directory"
    assert manual_resolved["source"]["canonical"].startswith("directory:")
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on manual main-marketplace: {err}"
        assert json.loads(out)["source"]["kind"] == "directory", runner

    # In-place payload loaded directly from main-marketplace also keeps directory identity without ledger.
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    manual_inplace = context_module.resolve_payload_source(
        payload_root=inplace_payload, plugin_id="agent-worktrees", copilot_home=copilot,
        project_root=None, environment=env,
    )
    assert manual_inplace["source"]["kind"] == "directory"
    assert manual_inplace["locator"]["kind"] == "directory"
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on unledgered in-place payload: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "directory", runner
        assert doc["locator"]["kind"] == "directory", runner

    # Once backed by a matching ledger entry (had_prior=False), both cached and in-place payloads
    # resolve to the logical upstream GitHub identity (keeping locator.kind=directory for in-place).
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": False,
                    "prior_value": None,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        },
    )
    for project_arg in (None, project):
        after = context_module.resolve_payload_source(
            payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot,
            project_root=project_arg, environment=env,
        )
        assert after["source"]["kind"] == "github"
        assert after["source"]["canonical"] == "github:thomasmichon/copilot-extensions"
        assert after["sourceFingerprint"] == before_no_checkout["sourceFingerprint"]
        assert after["marketplaceId"] == before_no_checkout["marketplaceId"]

        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=payload, copilot=copilot, durable=durable, project=project_arg, env=env,
        ):
            assert rc == 0, f"{runner} failed: {err}"
            doc = json.loads(out)
            assert doc["source"]["kind"] == "github", runner
            assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
            assert doc["sourceFingerprint"] == before_no_checkout["sourceFingerprint"], runner

    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on ledger-backed in-place payload: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
        assert doc["sourceFingerprint"] == before_no_checkout["sourceFingerprint"], runner
        assert doc["locator"]["kind"] == "installed", runner
        assert doc["locator"]["marketplaceKey"] == "copilot-extensions", runner
        assert Path(doc["payloadRoot"]).name == "agent-worktrees", runner

    # Ledger recording a legacy HTTPS git prior_value preserves that git logical identity
    # for both cached and in-place payloads, aliasing the profile's installed locator.
    git_prior = {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}}
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": True,
                    "prior_value": git_prior,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        },
    )
    for target_payload in (payload, inplace_payload):
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=target_payload, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed ({target_payload}): {err}"
            doc = json.loads(out)
            assert doc["source"]["kind"] == "git", runner
            assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions", runner
            assert doc["locator"]["kind"] == "installed", runner

    # Alternate COPILOT_EXTENSIONS_DURABLE_HOME must still resolve Manager's profile-root stamp & ledger.
    alt_durable = tmp_path / "alt-durable-home"
    alt_durable.mkdir()
    alt_env = {**env, "COPILOT_EXTENSIONS_DURABLE_HOME": str(alt_durable)}
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=alt_durable, project=None, env=alt_env,
    ):
        assert rc == 0, f"{runner} failed with alternate durable home: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "git", runner
        assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions", runner

    # When main-marketplace is verified under an explicit durable home and the profile suite has
    # a separate unrelated ledger, BOTH Python and Bash must read the explicit root's ledger.
    exp_root = tmp_path / "explicit-durable"
    exp_mp = exp_root / "main-marketplace"
    exp_mp.mkdir(parents=True)
    _write_marketplace_manifest(exp_mp)
    _write_json(
        exp_mp / ".github" / "release-pipeline-state.json",
        {"schema": "copilot-extensions.release-pipeline-state", "version": 1, "last_promotion": {"dev_head": "a" * 40}},
    )
    (exp_root / "install-footprint").write_text("new\n", encoding="utf-8")
    exp_stamp = {"source": {"source": "directory", "path": exp_mp.as_posix()}}
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": exp_stamp}})
    _write_json(
        exp_root / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": True,
                    "prior_value": git_prior,
                    "stamped_value": exp_stamp,
                    "pending": False,
                }
            },
        },
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=exp_root, project=None,
        env={**env, "COPILOT_EXTENSIONS_DURABLE_HOME": str(exp_root)},
    ):
        assert rc == 0, f"{runner} failed with dual ledgers: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "git", runner
        assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions", runner


def test_standing_global_stamp_and_temporary_checkout_promotion_coexist_in_both_entrypoints(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    committed = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}},
    )
    stamped_main = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": stamped_main}},
    )
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": False,
                    "prior_value": None,
                    "stamped_value": stamped_main,
                    "pending": False,
                }
            },
        },
    )
    temp_fp = tmp_path / "temp-promoted-footprint"
    temp_mp = temp_fp / "marketplace"
    temp_mp.mkdir(parents=True)
    _write_marketplace_manifest(temp_mp)
    _write_json(
        temp_fp / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "b" * 40,
            "source_tree": "c" * 40,
            "marketplace_dir": "marketplace",
        },
    )
    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": temp_mp.as_posix()}}}},
    )
    temp_env = {**env, "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT": str(temp_fp)}

    resolved = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot,
        project_root=project, environment=temp_env,
    )
    assert resolved["source"]["kind"] == "github"
    assert resolved["source"]["canonical"] == "github:example/copilot-extensions"

    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=temp_env,
    ):
        assert rc == 0, f"{runner} failed: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:example/copilot-extensions", runner

    # Explicit disable flag suppresses automatic checkout overlay recognition, while an existing
    # standing user settings.json stamp STILL resolves to its logical upstream identity outside a checkout.
    disabled_env = {**env, "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE": "1"}
    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix()}}}},
    )
    for runner, rc, _out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=disabled_env,
    ):
        assert rc != 0 and "Conflicting declarations" in err, (runner, rc, err)
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=disabled_env,
    ):
        assert rc == 0, f"{runner} failed on standing stamp with DISABLE=1: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": temp_mp.as_posix()}}}},
    )

    # An un-ledgered user-local settings.local.json pointing to main-marketplace keeps its
    # directory identity and therefore conflicts with a ledger-backed GitHub stamp in settings.json.
    _write_json(
        copilot / "settings.local.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix()}}}},
    )
    for runner, rc, _out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc != 0 and "Conflicting declarations" in err, (runner, rc, err)
    (copilot / "settings.local.json").unlink()

    # Un-restamped checkout still pointing to standing main-marketplace while temporary promotion
    # is active must NOT be treated as a checkout-authored conflict in either Python or Bash.
    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix()}}}},
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=temp_env,
    ):
        assert rc == 0, f"{runner} failed on un-restamped checkout under temp promotion: {err}"
        doc = json.loads(out)
        assert doc["source"]["canonical"] == "github:example/copilot-extensions", runner

    # UTF-8 BOM-prefixed "new" selector must be accepted in both Python and Bash under UTF-8 locales.
    (durable / "install-footprint").write_bytes(b"\xef\xbb\xbfnew\n")
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} rejected BOM-prefixed selector: {err}"
        assert json.loads(out)["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")

    # String JSON types ("true" for had_prior) must fail safe to directory identity consistently in both entrypoints.
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": "true",
                    "prior_value": {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}},
                    "stamped_value": {"source": {"source": "directory", "path": main_mp.as_posix()}},
                    "pending": False,
                }
            },
        },
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on string had_prior: {err}"
        assert json.loads(out)["source"]["kind"] == "directory", runner
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": False,
                    "prior_value": None,
                    "stamped_value": stamped_main,
                    "pending": False,
                }
            },
        },
    )

    (durable / "install-footprint").write_text("legacy\n", encoding="utf-8")
    for runner, rc, _out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=temp_env,
    ):
        assert rc != 0 and "Conflicting declarations" in err, (runner, rc, err)


def test_user_settings_leading_banner_supported_while_duplicates_and_non_user_banners_fail_in_both_entrypoints(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    committed = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}},
    )
    banner = "// operator settings header\n  // second comment line\n\n"
    stamped_banner = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": False,
                    "prior_value": None,
                    "stamped_value": stamped_banner,
                    "pending": False,
                }
            },
        },
    )
    (copilot / "settings.json").write_text(
        banner + json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": stamped_banner,
            }
        }),
        encoding="utf-8",
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc == 0, f"{runner} failed on user banner: {err}"
        doc = json.loads(out)
        assert doc["source"]["canonical"] == "github:example/copilot-extensions", runner

    # Bare carriage-return (\r), Unicode line-separator (\u2028), and UTF-8 BOM (with/without banner)
    # must behave identically in both Python and Bash for user settings.
    for raw_banner in (
        b"// bare-cr operator banner\r",
        "// unicode sep \u2028 still comment\n".encode("utf-8"),
        b"\xef\xbb\xbf",
        b"\xef\xbb\xbf// bom banner\n",
    ):
        (copilot / "settings.json").write_bytes(
            raw_banner + json.dumps({
                "extraKnownMarketplaces": {
                    "copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix()}},
                }
            }).encode("utf-8") + b"\n"
        )
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=payload, copilot=copilot, durable=durable, project=project, env=env,
        ):
            assert rc == 0, f"{runner} failed on user banner {raw_banner!r}: {err}"
            doc = json.loads(out)
            assert doc["source"]["canonical"] == "github:example/copilot-extensions", runner

    # Double UTF-8 BOM in user settings must be rejected consistently in both Python and Bash.
    (copilot / "settings.json").write_bytes(
        b"\xef\xbb\xbf\xef\xbb\xbf" + json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix()}},
            }
        }).encode("utf-8") + b"\n"
    )
    for runner, rc, _out, _err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc != 0, f"{runner} accepted double UTF-8 BOM in user settings"

    # UTF-8 BOM in non-user JSON (project settings / manifests / ledgers) remains rejected.
    proj_settings = project / ".github" / "copilot" / "settings.json"
    proj_settings.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}}).encode("utf-8")
    )
    with pytest.raises(context_module.InstallationContextError):
        context_module.read_json(proj_settings)
    for runner, rc, _out, _err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc != 0, f"{runner} accepted UTF-8 BOM in non-user project settings"
    _write_json(proj_settings, {"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}})

    # Duplicate keys inside bannered user settings still fail strictly in both entrypoints.
    (copilot / "settings.json").write_text(
        banner + '{"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "Example/copilot-extensions"}}, "copilot-extensions": {"source": {"source": "github", "repo": "Example/copilot-extensions"}}}}',
        encoding="utf-8",
    )
    for runner, rc, _out, _err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc != 0, f"{runner} accepted duplicate keys in bannered user settings"

    # Leading // banner in project settings (non-user file) still fails strictly in both entrypoints.
    (copilot / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}}),
        encoding="utf-8",
    )
    (project / ".github" / "copilot" / "settings.json").write_text(
        banner + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}}),
        encoding="utf-8",
    )
    for runner, rc, _out, _err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc != 0, f"{runner} accepted leading banner in non-user project settings"
    with pytest.raises(context_module.InstallationContextError):
        context_module.read_json(project / ".github" / "copilot" / "settings.json")


def test_multiline_selector_and_malformed_ledger_prior_parity_in_both_entrypoints(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": stamped}},
    )
    # 1. Incomplete GitHub prior_value in user ledger must NOT abort resolution; both entrypoints
    #    fail safe to the physical directory identity rather than inventing an unverified GitHub identity.
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": True,
                    "prior_value": {"source": {"source": "github", "repo": ""}},
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        },
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} aborted on incomplete ledger prior_value: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "directory", runner
        assert doc["source"]["canonical"].startswith("directory:"), runner

    # 2. Multiline selector ("new\nlegacy\n") must fail closed (never treated as standing "new")
    #    in both Python and Bash entrypoints.
    committed = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": committed}}},
    )
    (durable / "install-footprint").write_text("new\nlegacy\n", encoding="utf-8")
    with pytest.raises(context_module.InstallationContextError, match="Conflicting declarations"):
        context_module.resolve_payload_source(
            payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot,
            project_root=project, environment=env,
        )
    for runner, rc, _out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc != 0 and "Conflicting declarations" in err, (runner, rc, err)


def test_mirror_payload_preserves_verified_prior_directory_locator_in_both_entrypoints(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    """When a prior managed directory owns a namespace receipt before settings migration,
    resolving the replacement main-marketplace mirror payload keeps the verified prior
    directory locator (no false rebind) in both Python and Bash."""
    copilot, _cached, _project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    mirror_payload = main_mp / "plugins" / "agent-worktrees"
    mirror_payload.mkdir(parents=True, exist_ok=True)
    _write_json(mirror_payload / "plugin.json", {"name": "agent-worktrees", "version": "1.0.0"})
    _write_json(
        main_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        },
    )

    prior_dir = durable / "promoted-footprint" / "marketplace"
    prior_payload = prior_dir / "plugins" / "agent-worktrees"
    prior_payload.mkdir(parents=True, exist_ok=True)
    _write_json(prior_payload / "plugin.json", {"name": "agent-worktrees", "version": "0.9.0"})
    _write_json(
        prior_dir / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        },
    )
    # Create the pre-migration namespace receipt owned by the prior managed directory.
    stamped_before = cast(Any, context_module).stamp_context(
        payload_version="0.9.0",
        payload_origin="directory",
        expected_namespace_generation=0,
        expected_install_generation=0,
        payload_root=prior_payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        durable_home=durable,
        environment=env,
    )
    assert stamped_before["source"]["kind"] == "directory"
    prior_fp = stamped_before["sourceFingerprint"]
    prior_mid = stamped_before["marketplaceId"]

    # Now migrate user settings.json to main-marketplace with ledger upstream_source pointing at prior_dir.
    stamped_main = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    prior_src = {"source": "directory", "path": prior_dir.as_posix()}
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped_main}})
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                str((copilot / "settings.json").resolve()): {
                    "settings_path": str((copilot / "settings.json").resolve()),
                    "had_prior": True,
                    "prior_value": {"source": prior_src},
                    "upstream_source": prior_src,
                    "stamped_value": stamped_main,
                    "pending": False,
                }
            },
        },
    )

    # Both Python and Bash must resolve the mirror payload cleanly without rebindRequired,
    # keeping the prior directory fingerprint and directory locator!
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=mirror_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} falsely rejected migrated directory binding: {err}"
        doc = json.loads(out)
        assert doc["rebindRequired"] is False, runner
        assert doc["marketplaceId"] == prior_mid, runner
        assert doc["sourceFingerprint"] == prior_fp, runner
        assert doc["locator"]["kind"] == "directory", runner
        assert Path(doc["locator"]["marketplaceRoot"]).resolve() == prior_dir.resolve(), runner


def _find_git_bash_on_windows() -> str | None:
    if os.name != "nt":
        return None
    import shutil
    import subprocess

    candidates: list[Path] = []
    git_exe = shutil.which("git")
    if git_exe:
        git_root = Path(git_exe).resolve().parent.parent
        candidates.extend([git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe"])
    candidates.append(Path(r"C:\Program Files\Git\bin\bash.exe"))
    for cand in candidates:
        if not cand.is_file():
            continue
        ver = subprocess.run(
            [str(cand), "--noprofile", "--norc", "-c", 'printf "%s.%s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if ver.returncode == 0:
            try:
                major, minor = (int(p) for p in ver.stdout.split(".", 1))
            except ValueError:
                continue
            if (major, minor) >= (4, 4):
                return str(cand)
    return None


@pytest.mark.skipif(os.name != "nt", reason="Git Bash Windows drive-path conversion test is Windows-only")
def test_git_bash_resolves_windows_written_main_marketplace_stamp_and_ledger(
    tmp_path: Path,
) -> None:
    import subprocess

    bash = _find_git_bash_on_windows()
    if bash is None:
        pytest.skip("Git Bash >= 4.4 not available on this Windows host")
    copilot, payload, _project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    # Windows writer emits C:/.../main-marketplace in settings.json and lowercased Windows paths in ledger.
    win_mp = main_mp.resolve().as_posix()
    assert len(win_mp) > 2 and win_mp[1] == ":", win_mp
    win_sp = str((copilot / "settings.json").resolve())
    stamped = {"source": {"source": "directory", "path": win_mp}}
    git_prior = {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": stamped}},
    )
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                os.path.normcase(os.path.normpath(win_sp)): {
                    "settings_path": win_sp,
                    "had_prior": True,
                    "prior_value": git_prior,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        },
    )

    def to_msys(p: Path) -> str:
        proc = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", 'cygpath -u -- "$1"', "_", str(p.resolve())],
            capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
        )
        return proc.stdout.strip()

    child_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("COPILOT_EXTENSIONS_") and k != "COPILOT_PLUGIN_ROOT"
    }
    child_env.update(env)
    child_env["HOME"] = to_msys(Path(env["HOME"]))
    inplace_payload = main_mp / "plugins" / "agent-worktrees"

    for target_payload in (payload, inplace_payload):
        proc = subprocess.run(
            [
                bash,
                to_msys(LIB / "installation-context.sh"),
                "resolve",
                "--payload-root", to_msys(target_payload),
                "--plugin-id", "agent-worktrees",
                "--copilot-home", to_msys(copilot),
                "--durable-home", to_msys(durable),
            ],
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=120,
        )
        assert proc.returncode == 0, f"Git Bash failed ({target_payload}): {proc.stderr}"
        doc = json.loads(proc.stdout)
        assert doc["source"]["kind"] == "git"
        assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions"
        assert doc["locator"]["kind"] == "installed"

    # When Git Bash HOME differs from USERPROFILE and --durable-home points elsewhere,
    # _mroot prefers USERPROFILE on Windows shells just like Python.
    decoy_home = tmp_path / "decoy-bash-home"
    decoy_home.mkdir()
    alt_durable = tmp_path / "alt-bash-durable"
    alt_durable.mkdir()
    diff_env = {**child_env, "HOME": to_msys(decoy_home), "USERPROFILE": str(Path(env["USERPROFILE"]).resolve())}
    proc_up = subprocess.run(
        [
            bash,
            to_msys(LIB / "installation-context.sh"),
            "resolve",
            "--payload-root", to_msys(payload),
            "--plugin-id", "agent-worktrees",
            "--copilot-home", to_msys(copilot),
            "--durable-home", to_msys(alt_durable),
        ],
        env=diff_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=120,
    )
    assert proc_up.returncode == 0, f"Git Bash USERPROFILE lookup failed: {proc_up.stderr}"
    assert json.loads(proc_up.stdout)["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions"

    # Recorded prior managed directory produces the exact same canonical path, sourceFingerprint,
    # and marketplaceId in both Python and Git Bash on Windows (native Windows path spelling).
    managed_dir = durable / "promoted-footprint" / "marketplace"
    managed_prior = {"source": {"source": "directory", "path": managed_dir.as_posix()}}
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                os.path.normcase(os.path.normpath(win_sp)): {
                    "settings_path": win_sp,
                    "had_prior": True,
                    "prior_value": managed_prior,
                    "stamped_value": stamped,
                    "pending": False,
                    "upstream_source": managed_prior["source"],
                }
            },
        },
    )
    py_dir_res = subprocess.run(
        [
            sys.executable, str(LIB / "installation_context.py"), "resolve",
            "--payload-root", str(payload), "--plugin-id", "agent-worktrees",
            "--copilot-home", str(copilot), "--durable-home", str(durable),
        ],
        env={**os.environ, **env}, capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    py_dir_doc = json.loads(py_dir_res.stdout)
    bash_dir_res = subprocess.run(
        [
            bash, to_msys(LIB / "installation-context.sh"), "resolve",
            "--payload-root", to_msys(payload), "--plugin-id", "agent-worktrees",
            "--copilot-home", to_msys(copilot), "--durable-home", to_msys(durable),
        ],
        env=child_env, capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    assert bash_dir_res.returncode == 0, f"Git Bash managed dir failed: {bash_dir_res.stderr}"
    bash_dir_doc = json.loads(bash_dir_res.stdout)
    assert bash_dir_doc["source"]["canonical"] == py_dir_doc["source"]["canonical"]
    assert bash_dir_doc["sourceFingerprint"] == py_dir_doc["sourceFingerprint"]
    assert bash_dir_doc["marketplaceId"] == py_dir_doc["marketplaceId"]

    # Capture a real Git Bash binding (directory:/c/...) BEFORE reconciliation, then reconcile to
    # main-marketplace; both Git Bash and Python must resolve back to that captured binding afterward.
    managed_dir.mkdir(parents=True, exist_ok=True)
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": managed_prior}})
    pre_bash = subprocess.run(
        [
            bash, to_msys(LIB / "installation-context.sh"), "resolve",
            "--payload-root", to_msys(payload), "--plugin-id", "agent-worktrees",
            "--copilot-home", to_msys(copilot), "--durable-home", to_msys(durable),
        ],
        env=child_env, capture_output=True, text=True, encoding="utf-8", check=True, timeout=120,
    )
    pre_doc = json.loads(pre_bash.stdout)
    assert pre_doc["source"]["canonical"].startswith("directory:/"), pre_doc
    dm_path = durable.parent / ".agent-worktrees" / "deploy-manifest.json"
    _write_json(
        dm_path,
        {
            "commandBinding": {
                "pluginId": "agent-worktrees",
                "sourceFingerprint": pre_doc["sourceFingerprint"],
            }
        },
    )
    # Reconcile settings.json to main-marketplace and remove managed_dir.
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    import shutil as _shutil

    _shutil.rmtree(managed_dir)
    post_bash = subprocess.run(
        [
            bash, to_msys(LIB / "installation-context.sh"), "resolve",
            "--payload-root", to_msys(payload), "--plugin-id", "agent-worktrees",
            "--copilot-home", to_msys(copilot), "--durable-home", to_msys(durable),
        ],
        env=child_env, capture_output=True, text=True, encoding="utf-8", check=True, timeout=120,
    )
    post_py = subprocess.run(
        [
            sys.executable, str(LIB / "installation_context.py"), "resolve",
            "--payload-root", str(payload), "--plugin-id", "agent-worktrees",
            "--copilot-home", str(copilot), "--durable-home", str(durable),
        ],
        env={**os.environ, **env}, capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    assert json.loads(post_bash.stdout)["sourceFingerprint"] == pre_doc["sourceFingerprint"]
    assert json.loads(post_py.stdout)["sourceFingerprint"] == pre_doc["sourceFingerprint"]
    assert json.loads(post_bash.stdout)["source"]["canonical"] == pre_doc["source"]["canonical"]
    assert json.loads(post_py.stdout)["source"]["canonical"] == pre_doc["source"]["canonical"]
    dm_path.unlink()

    # Windows UNC network-share paths (\\server\share\... and \\?\UNC\server\share\...) normalize
    # cleanly in Git Bash _win_path_into so UNC ledger keys are treated as absolute and comparable,
    # and _win_native_into converts them back to native Windows spelling.
    unc_probe = subprocess.run(
        [
            bash, "--noprofile", "--norc", "-c",
            'eval "$(awk \'/^_is_win_shell\\(\\)/,/^canonical_path\\(\\)/\' "$1" | sed \'$d\')"\n'
            'IFS= read -r p1; IFS= read -r p2\n'
            '_win_path_into u1 "$p1"\n'
            '_win_path_into u2 "$p2"\n'
            '_win_native_into n1 "$u1"\n'
            'printf "%s\\n%s\\n%s\\n" "$u1" "$u2" "$n1"\n',
            "_",
            to_msys(LIB / "installation-context.sh"),
        ],
        input=(r"\\filesrv\profiles\u\.copilot\settings.json" + "\n" + r"\\?\UNC\filesrv\profiles\u\.copilot\settings.json" + "\n").encode("utf-8"),
        capture_output=True, check=True, timeout=30,
    )
    u1, u2, n1 = unc_probe.stdout.decode("utf-8").splitlines()[:3]
    assert u1 == "//filesrv/profiles/u/.copilot/settings.json"
    assert u2 == "//filesrv/profiles/u/.copilot/settings.json"
    assert n1 == r"\\filesrv\profiles\u\.copilot\settings.json"


def test_mirror_switch_and_rollback_preserve_existing_installed_namespace_receipt_and_ledger_bounds(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    """Switching from installed cache to main-marketplace and rolling back preserves an existing
    installed namespace.json receipt without explicit-rebind errors; multi-profile ledgers resolve
    in one pass while oversized (>64 KiB) ledgers fail closed in both Python and Bash."""
    copilot, payload, _project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": gh_prior}})

    # 1. Establish a real installed namespace.json receipt BEFORE switching to main-marketplace.
    resolved_before = context_module.resolve_context(
        payload_root=payload, plugin_id="agent-worktrees",
        copilot_home=copilot, durable_home=durable, environment=env,
    )
    getattr(context_module, "stamp_context")(
        payload_version="1.0.0",
        payload_origin="installed",
        expected_namespace_generation=0,
        expected_install_generation=0,
        payload_root=payload,
        plugin_id="agent-worktrees",
        copilot_home=copilot,
        durable_home=durable,
        environment=env,
    )
    ns_path = durable / "marketplaces" / resolved_before["marketplaceId"] / "namespace.json"
    assert ns_path.is_file()

    # 2. Switch to main-marketplace with a multi-profile ledger (20 profiles).
    entries: dict[str, object] = {
        str((tmp_path / f"other-profile-{i}" / "settings.json").resolve()): {
            "settings_path": str((tmp_path / f"other-profile-{i}" / "settings.json").resolve()),
            "had_prior": True, "prior_value": gh_prior, "stamped_value": stamped, "pending": False,
        }
        for i in range(19)
    }
    sp_key = str((copilot / "settings.json").resolve())
    entries[sp_key] = {
        "settings_path": sp_key, "had_prior": True,
        "prior_value": gh_prior, "stamped_value": stamped, "pending": False,
    }
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    ledger_path = durable / "agent-worktrees" / "promoted-user-marketplace.json"
    _write_json(
        ledger_path,
        {"schema": "copilot-extensions.promoted-user-marketplace", "version": 1, "entries": entries},
    )

    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed after switch with existing installed receipt: {err}"
        doc = json.loads(out)
        assert doc["sourceFingerprint"] == resolved_before["sourceFingerprint"], runner
        assert doc["marketplaceId"] == resolved_before["marketplaceId"], runner
        assert doc["locator"]["kind"] == "installed", runner
        assert Path(doc["payloadRoot"]).name == "agent-worktrees", runner

    # 3. Roll back to GitHub declaration: installed cache resolves against the same receipt cleanly.
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": gh_prior}})
    ledger_path.unlink()
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed after rollback with existing installed receipt: {err}"
        doc = json.loads(out)
        assert doc["sourceFingerprint"] == resolved_before["sourceFingerprint"], runner
        assert doc["locator"]["kind"] == "installed", runner

    # 3b. Trailing .git on a GitHub prior_value strips identically in both Python and Bash.
    gh_dotgit = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions.git"}}
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    _write_json(
        ledger_path,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": True,
                    "prior_value": gh_dotgit, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on github .git suffix: {err}"
        doc = json.loads(out)
        assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
        assert doc["sourceFingerprint"] == resolved_before["sourceFingerprint"], runner

    # 4. Exact 65,537-byte ledger ending in a newline fails closed (falls back to physical directory identity).
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    ns_path.unlink()
    base_doc = {"schema": "copilot-extensions.promoted-user-marketplace", "version": 1, "entries": entries}
    base_raw = json.dumps(base_doc)
    pad_len = 65537 - len(base_raw) - 1  # trailing newline makes total exactly 65,537 raw bytes
    assert pad_len > 0
    ledger_path.write_bytes((base_raw + (" " * pad_len) + "\n").encode("utf-8"))
    assert ledger_path.stat().st_size == 65537
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} unexpected error on oversized ledger: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "directory", runner
        assert doc["locator"]["kind"] == "directory", runner


def test_standing_main_managed_prior_equivalent_checkout_and_inplace_guards_in_both_entrypoints(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    sp_key = str((copilot / "settings.json").resolve())

    # 1. Equivalent unpinned HTTPS git prior vs committed GitHub checkout retains the recorded git identity.
    git_prior = {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}}
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}},
    )
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": True,
                    "prior_value": git_prior, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc == 0, f"{runner} failed on equivalent unpinned git/github checkout: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "git", runner
        assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions", runner

    # 1b. When the user stamp had NO prior declaration (had_prior=False, even with default
    #     upstream_source recorded), a checkout's unpinned HTTPS git declaration keeps its exact
    #     git identity & fingerprint in both Python and Bash.
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": git_prior}},
    )
    for with_default_us in (False, True):
        rec_no_prior: dict[str, object] = {
            "settings_path": sp_key, "had_prior": False,
            "prior_value": None, "stamped_value": stamped, "pending": False,
        }
        if with_default_us:
            rec_no_prior["upstream_source"] = {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
        _write_json(
            durable / "agent-worktrees" / "promoted-user-marketplace.json",
            {
                "schema": "copilot-extensions.promoted-user-marketplace",
                "version": 1,
                "entries": {sp_key: rec_no_prior},
            },
        )
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=payload, copilot=copilot, durable=durable, project=project, env=env,
        ):
            assert rc == 0, f"{runner} failed on no-prior user stamp vs git checkout: {err}"
            doc = json.loads(out)
            assert doc["source"]["kind"] == "git", runner
            assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions", runner
        # In-place main-marketplace payload also reuses the checkout's equivalent unpinned HTTPS git source
        # when had_prior=False so cache and mirror assign the exact same sourceFingerprint.
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=inplace_payload, copilot=copilot, durable=durable, project=project, env=env,
        ):
            assert rc == 0, f"{runner} failed on in-place no-prior vs git checkout: {err}"
            doc = json.loads(out)
            assert doc["source"]["kind"] == "git", runner
            assert doc["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions", runner

    # Malformed sibling project settings file (.claude/settings.json) causes BOTH Python and Bash
    # in-place resolvers to fall back cleanly to the ledger's upstream identity (no divergence).
    bad_claude = project / ".claude" / "settings.json"
    bad_claude.parent.mkdir(parents=True, exist_ok=True)
    bad_claude.write_text("{not valid json", encoding="utf-8")
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc == 0, f"{runner} failed on malformed sibling project settings: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
    bad_claude.unlink()

    # Verified existing owner bound directly to directory:<main-marketplace> (deploy-manifest.json)
    # preserves its directory identity after reconciliation, whereas a GitHub-bound owner resolves
    # to github:thomasmichon/copilot-extensions — in BOTH Python and Bash.
    cm: Any = context_module
    dir_ident = cm.source_identity(
        cm.normalize_source({"source": "directory", "path": str(main_mp)}, main_mp),
        "copilot-extensions",
    )
    gh_ident = cm.source_identity(
        cm.normalize_source({"source": "github", "repo": "ThomasMichon/copilot-extensions"}, copilot),
        "copilot-extensions",
    )
    legacy_dm = durable.parent / ".agent-worktrees" / "deploy-manifest.json"
    legacy_dm.parent.mkdir(parents=True, exist_ok=True)
    _write_json(
        legacy_dm,
        {"commandBinding": {"pluginId": "agent-worktrees", "sourceFingerprint": dir_ident["fingerprint"]}},
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed for existing mirror-bound owner: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "directory", runner
        assert doc["sourceFingerprint"] == dir_ident["fingerprint"], runner
    _write_json(
        legacy_dm,
        {"commandBinding": {"pluginId": "agent-worktrees", "sourceFingerprint": gh_ident["fingerprint"]}},
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed for existing GitHub-bound owner: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["sourceFingerprint"] == gh_ident["fingerprint"], runner
    legacy_dm.unlink()

    # A genuinely different project repository still uses the project's declared identity
    # when the user stamp had NO prior declaration (had_prior=False), but MUST NOT relabel
    # the in-place main-marketplace mirror as a fork, and MUST report a conflict when had_prior=True.
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "Example/copilot-extensions"}}}},
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc == 0, f"{runner} failed on distinct project repo with no user prior: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:example/copilot-extensions", runner
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=project, env=env,
    ):
        assert rc == 0, f"{runner} failed on in-place mirror vs fork checkout: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner

    # 1c. During an active mirror refresh (.local-promotion-in-progress.json present), cached installed
    #     plugins STILL resolve their ledger-owned stamp to the recorded upstream identity, while
    #     direct in-place mirror launches fail closed with a retryable error instead of falling back
    #     to directory identity and losing the upstream runtime binding.
    in_prog = main_mp / ".local-promotion-in-progress.json"
    in_prog.write_text("{}", encoding="utf-8")
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on cached plugin during mirror refresh: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "github", runner
        assert doc["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
    for runner, rc, _out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc != 0, f"{runner} fell back to directory identity on in-progress stamped mirror"
        assert "retry" in err.lower() or "refreshed" in err.lower(), (runner, err)
    in_prog.unlink()

    # 1d. Launch-path resolution checks only the requested plugin (never walks unrelated catalog entries).
    mp_manifest = main_mp / ".github" / "plugin" / "marketplace.json"
    orig_manifest_bytes = mp_manifest.read_bytes()
    _write_json(
        mp_manifest,
        {
            "name": "copilot-extensions",
            "plugins": [
                {"name": "agent-worktrees", "source": "./plugins/agent-worktrees"},
                {"name": "unrelated-missing", "source": "./plugins/does-not-exist"},
            ],
        },
    )
    for target in (payload, inplace_payload):
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=target, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} walked unrelated catalog plugin ({target}): {err}"
            assert json.loads(out)["source"]["canonical"] == "github:thomasmichon/copilot-extensions", runner
    mp_manifest.write_bytes(orig_manifest_bytes)

    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": True,
                    "prior_value": git_prior, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    for conflicting_src in (
        {"source": "github", "repo": "Example/copilot-extensions"},
        {"source": "github", "repo": "ThomasMichon/copilot-extensions", "ref": "v1"},
    ):
        _write_json(
            project / ".github" / "copilot" / "settings.json",
            {"extraKnownMarketplaces": {"copilot-extensions": {"source": conflicting_src}}},
        )
        for runner, rc, _out, err in _run_resolve_entrypoints(
            payload=payload, copilot=copilot, durable=durable, project=project, env=env,
        ):
            assert rc != 0 and "Conflicting declarations" in err, (runner, conflicting_src, rc, err)

    # 2. Verified migration from a stale Manager-owned promoted-footprint directory preserves
    #    the verified prior directory identity in upstream_source so pre-reconciliation bindings
    #    match even after promoted-footprint/ disappears, while outside-suite directories are refused.
    pf_root = durable / "promoted-footprint"
    managed_dir = pf_root / "marketplace"
    managed_prior = {"source": {"source": "directory", "path": managed_dir.as_posix()}}
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": True,
                    "prior_value": managed_prior, "stamped_value": stamped, "pending": False,
                    "upstream_source": managed_prior["source"],
                }
            },
        },
    )
    assert not (pf_root / "promoted-footprint.json").exists()
    assert not managed_dir.exists()
    for target in (payload, inplace_payload):
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=target, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed on recorded managed directory upstream_source: {err}"
            doc = json.loads(out)
            assert doc["source"]["kind"] == "directory", runner
            assert doc["source"]["canonical"].endswith("/promoted-footprint/marketplace") or doc["source"]["canonical"].endswith("\\promoted-footprint\\marketplace"), (runner, doc["source"]["canonical"])

    # An arbitrary non-managed directory prior (outside durable root) keeps main-marketplace identity.
    unmanaged_prior = {"source": {"source": "directory", "path": (tmp_path / "manual-fork").as_posix()}}
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": True,
                    "prior_value": unmanaged_prior, "stamped_value": stamped, "pending": False,
                    "upstream_source": unmanaged_prior["source"],
                }
            },
        },
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on unmanaged prior dir: {err}"
        doc = json.loads(out)
        assert doc["source"]["kind"] == "directory", runner
        assert doc["source"]["canonical"].endswith("main-marketplace"), (runner, doc["source"]["canonical"])

    # 3. In-place resolver rejects // banners in the rollback ledger (banner mode scoped to settings.json only).
    ledger_file = durable / "agent-worktrees" / "promoted-user-marketplace.json"
    ledger_file.write_text(
        "// banner not allowed in ledger\n" + json.dumps({
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": False,
                    "prior_value": None, "stamped_value": stamped, "pending": False,
                }
            },
        }),
        encoding="utf-8",
    )
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on bannered ledger: {err}"
        assert json.loads(out)["source"]["kind"] == "directory", runner

    # 4. In-place resolver ignores rollback identity when the live declaration has a ref or stableId.
    _write_json(
        ledger_file,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": sp_key, "had_prior": False,
                    "prior_value": None, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    for extra in ({"ref": "v1"}, {"stableId": "pinned-local"}):
        _write_json(
            copilot / "settings.json",
            {"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix(), **extra}}}},
        )
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed on pinned live declaration {extra}: {err}"
            assert json.loads(out)["source"]["kind"] == "directory", (runner, extra)


def test_bash_user_settings_utf8_bom_allowed_while_project_and_ledger_bom_rejected(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    """UTF-8 BOM is stripped in user settings.json for both Python and Bash, while project
    settings and the rollback ledger continue to reject UTF-8 BOMs."""
    import subprocess

    bash = _find_git_bash_on_windows() if os.name == "nt" else "bash"
    if bash is None:
        pytest.skip("Git Bash >= 4.4 not available on this Windows host")

    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    sp = copilot / "settings.json"
    sp_key = os.path.normcase(os.path.normpath(str(sp.resolve())))
    ledger = durable / "agent-worktrees" / "promoted-user-marketplace.json"

    def to_sh(p: Path) -> str:
        if os.name != "nt":
            return str(p.resolve())
        return subprocess.run(
            [bash, "--noprofile", "--norc", "-c", 'cygpath -u -- "$1"', "_", str(p.resolve())],
            capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
        ).stdout.strip()

    child_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("COPILOT_EXTENSIONS_") and k != "COPILOT_PLUGIN_ROOT"
    }
    child_env.update(env)
    if os.name == "nt":
        child_env["HOME"] = to_sh(Path(env["HOME"]))

    def run_bash(target_payload: Path, proj: Path | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [
            bash, to_sh(LIB / "installation-context.sh"), "resolve",
            "--payload-root", to_sh(target_payload),
            "--plugin-id", "agent-worktrees",
            "--copilot-home", to_sh(copilot),
            "--durable-home", to_sh(durable),
        ]
        if proj is not None:
            cmd.extend(["--project-root", to_sh(proj)])
        return subprocess.run(cmd, env=child_env, capture_output=True, text=True, encoding="utf-8", check=False, timeout=120)

    # 1. User settings.json with UTF-8 BOM + // banner resolves identically in Python and Bash.
    sp.write_bytes(
        b"\xef\xbb\xbf// user banner\n"
        + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}).encode("utf-8")
    )
    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": str(sp.resolve()), "had_prior": True,
                    "prior_value": gh_prior, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    py_res = context_module.resolve_payload_source(
        payload_root=payload, plugin_id="agent-worktrees", copilot_home=copilot, environment=env,
    )
    assert py_res["source"]["canonical"] == "github:thomasmichon/copilot-extensions"
    for tgt in (payload, inplace_payload):
        sh_res = run_bash(tgt)
        assert sh_res.returncode == 0, f"Bash failed on BOM user settings ({tgt}): {sh_res.stderr}"
        assert json.loads(sh_res.stdout)["source"]["canonical"] == "github:thomasmichon/copilot-extensions"

    # 2. Project settings.json with UTF-8 BOM remains rejected in Bash.
    proj_sp = project / ".github" / "copilot" / "settings.json"
    proj_sp.parent.mkdir(parents=True, exist_ok=True)
    proj_sp.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}).encode("utf-8")
    )
    sh_proj = run_bash(payload, project)
    assert sh_proj.returncode != 0
    assert "UTF-8 BOM" in sh_proj.stderr

    # 3. Rollback ledger with UTF-8 BOM remains rejected in Bash (falls back to directory identity).
    ledger.write_bytes(b"\xef\xbb\xbf" + ledger.read_bytes())
    sh_ledger = run_bash(inplace_payload)
    assert sh_ledger.returncode == 0, sh_ledger.stderr
    assert json.loads(sh_ledger.stdout)["source"]["kind"] == "directory"

    # 4. AWK -v target escaping preserves literal backslash escapes (e.g. \t) in POSIX COPILOT_HOME paths.
    bs_key = r"/tmp/user\tprofile/.copilot/settings.json"
    bs_ledger = tmp_path / "backslash-ledger.json"
    _write_json(
        bs_ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                bs_key: {
                    "settings_path": bs_key, "had_prior": True,
                    "prior_value": gh_prior, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    bs_probe = subprocess.run(
        [
            bash, "--noprofile", "--norc", "-c",
            '{ head -c 65537 -- "$2" && printf X; } | INSTALLATION_CONTEXT_LEDGER_TARGET="$1" LC_ALL=C awk -f "$3" -v mode=ledger -v is_win=0',
            "_", bs_key, to_sh(bs_ledger), to_sh(LIB / "json-query.awk"),
        ],
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=30,
    )
    assert bs_probe.returncode == 0, bs_probe.stderr
    assert "pr0\tstring\t" in bs_probe.stdout

    # 5. Incomplete prior marketplace source in ledger falls back to directory identity in Bash
    #    instead of aborting the resolver inside normalize_source.
    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": str(sp.resolve()), "had_prior": True,
                    "prior_value": {"source": {"source": "git"}}, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    sh_incomp = run_bash(inplace_payload)
    assert sh_incomp.returncode == 0, sh_incomp.stderr
    assert json.loads(sh_incomp.stdout)["source"]["kind"] == "directory"

    # 6. Case-distinct POSIX profile keys (.copilot-work vs .copilot-Work) in ledger entries are
    #    both readable in AWK (is_win=0) and Python (on POSIX), while exact duplicate keys fail.
    k_lo = "/home/user/.copilot-work/settings.json"
    k_hi = "/home/user/.copilot-Work/settings.json"
    case_ledger = tmp_path / "case-distinct-ledger.json"
    _write_json(
        case_ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                k_lo: {
                    "settings_path": k_lo, "had_prior": True,
                    "prior_value": {"source": {"source": "github", "repo": "OrgOne/copilot-extensions"}},
                    "stamped_value": stamped, "pending": False,
                },
                k_hi: {
                    "settings_path": k_hi, "had_prior": True,
                    "prior_value": {"source": {"source": "github", "repo": "OrgTwo/copilot-extensions"}},
                    "stamped_value": stamped, "pending": False,
                },
            },
        },
    )
    for key_cand, expected_repo in ((k_lo, "OrgOne/copilot-extensions"), (k_hi, "OrgTwo/copilot-extensions")):
        awk_res = subprocess.run(
            [
                bash, "--noprofile", "--norc", "-c",
                '{ head -c 65537 -- "$2" && printf X; } | INSTALLATION_CONTEXT_LEDGER_TARGET="$1" LC_ALL=C awk -f "$3" -v mode=ledger -v is_win=0',
                "_", key_cand, to_sh(case_ledger), to_sh(LIB / "json-query.awk"),
            ],
            capture_output=True, text=True, encoding="utf-8", check=False, timeout=30,
        )
        assert awk_res.returncode == 0, awk_res.stderr
        assert expected_repo.encode("utf-8").hex() in awk_res.stdout
    if os.name != "nt":
        assert getattr(context_module, "_read_ledger_json")(case_ledger) is not None
    # Exact duplicate keys remain rejected in both Python and AWK.
    dup_ledger = tmp_path / "dup-ledger.json"
    dup_ledger.write_text(
        '{"schema":"copilot-extensions.promoted-user-marketplace","version":1,"entries":{"/a/settings.json":{},"/a/settings.json":{}}}\n',
        encoding="utf-8",
    )
    assert getattr(context_module, "_read_ledger_json")(dup_ledger) is None
    dup_awk = subprocess.run(
        [
            bash, "--noprofile", "--norc", "-c",
            '{ head -c 65537 -- "$2" && printf X; } | INSTALLATION_CONTEXT_LEDGER_TARGET="$1" LC_ALL=C awk -f "$3" -v mode=ledger -v is_win=0',
            "_", "/a/settings.json", to_sh(dup_ledger), to_sh(LIB / "json-query.awk"),
        ],
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=30,
    )
    assert dup_awk.returncode != 0


def test_user_ledger_matches_lexically_without_following_profile_symlinks(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    """User marketplace ledger matching uses lexical _lkey (no symlink resolution) in both
    entries and flat formats so a symlinked old profile path cannot hijack another profile."""
    copilot, payload, _project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    _write_json(copilot / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": stamped}})

    old_alias = tmp_path / "old-profile-alias"
    linked = False
    try:
        old_alias.symlink_to(copilot, target_is_directory=True)
        linked = True
    except OSError:
        if os.name == "nt":
            import subprocess
            linked = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(old_alias), str(copilot)],
                capture_output=True, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).returncode == 0
    if not linked:
        pytest.skip("Directory symlinks/junctions unavailable on this host")

    alias_sp = old_alias / "settings.json"
    real_sp = copilot / "settings.json"
    alias_key = os.path.normcase(os.path.normpath(os.path.abspath(str(alias_sp))))
    real_key = os.path.normcase(os.path.normpath(os.path.abspath(str(real_sp))))
    assert alias_key != real_key

    ledger = durable / "agent-worktrees" / "promoted-user-marketplace.json"
    wrong_prior = {"source": {"source": "github", "repo": "WrongOrg/copilot-extensions"}}
    right_prior = {"source": {"source": "github", "repo": "RightOrg/copilot-extensions"}}

    # 1. Entries format: old symlinked alias listed first must NOT take precedence over real_key.
    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                alias_key: {
                    "settings_path": str(alias_sp), "had_prior": True,
                    "prior_value": wrong_prior, "stamped_value": stamped, "pending": False,
                },
                real_key: {
                    "settings_path": str(real_sp), "had_prior": True,
                    "prior_value": right_prior, "stamped_value": stamped, "pending": False,
                },
            },
        },
    )
    for tgt in (payload, inplace_payload):
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=tgt, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed ({tgt}): {err}"
            assert json.loads(out)["source"]["canonical"] == "github:rightorg/copilot-extensions", runner

    # 2. Flat format: flat record keyed by symlinked alias must NOT match real_sp.
    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "settings_path": str(alias_sp), "had_prior": True,
            "prior_value": wrong_prior, "stamped_value": stamped, "pending": False,
        },
    )
    for tgt in (payload, inplace_payload):
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=tgt, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed on flat alias ({tgt}): {err}"
            assert json.loads(out)["source"]["kind"] == "directory", runner


def test_oversized_and_unreadable_user_settings_fail_closed_in_python_and_bash(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    """Both Python and Bash enforce the same 2 MiB user settings.json bound and report
    oversized or invalid profiles separately from an absent declaration."""
    copilot, payload, _project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp = copilot / "settings.json"
    sp_key = os.path.normcase(os.path.normpath(os.path.abspath(str(sp))))
    _write_json(
        durable / "agent-worktrees" / "promoted-user-marketplace.json",
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": str(sp), "had_prior": False,
                    "prior_value": None, "stamped_value": stamped, "pending": False,
                },
            },
        },
    )

    # 1. Absent settings.json -> absent declaration -> direct mirror uses directory identity cleanly.
    sp.unlink(missing_ok=True)
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on absent settings.json: {err}"
        assert json.loads(out)["source"]["kind"] == "directory", runner

    # 2. Valid settings.json without copilot-extensions -> absent declaration -> directory identity.
    _write_json(sp, {"theme": "dark"})
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on unstamped settings.json: {err}"
        assert json.loads(out)["source"]["kind"] == "directory", runner

    # 3. Oversized (> 2 MiB) stamped settings.json fails closed in BOTH Python and Bash
    #    for BOTH direct mirror launch and installed-plugins payload (never silently switching to directory).
    base_doc = json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}, "pad": ""})
    pad_len = (2 * 1024 * 1024) - len(base_doc) + 64
    sp.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}, "pad": "a" * pad_len}),
        encoding="utf-8",
    )
    assert sp.stat().st_size > 2 * 1024 * 1024
    for tgt in (inplace_payload, payload):
        for runner, rc, _out, err in _run_resolve_entrypoints(
            payload=tgt, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc != 0, f"{runner} unexpectedly succeeded on oversized settings.json ({tgt})"
            assert "2097152" in err or "exceeds" in err.lower(), (runner, tgt, err)

    # 4. Malformed user settings.json on standing main-marketplace fails closed in BOTH Python and Bash.
    sp.write_text("{corrupt-user-settings", encoding="utf-8")
    for runner, rc, _out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc != 0, f"{runner} unexpectedly succeeded on malformed settings.json"
        assert "invalid" in err.lower(), (runner, err)

    # 5. Non-finite JSON constants (NaN / Infinity / -Infinity) in bannered user settings.json
    #    are rejected in BOTH Python and Bash.
    for const_tok in ("NaN", "Infinity", "-Infinity"):
        sp.write_text(
            "// user settings banner\n"
            f'{{"other": {const_tok}, "extraKnownMarketplaces": {{"copilot-extensions": {json.dumps(stamped)}}}}}\n',
            encoding="utf-8",
        )
        for tgt in (inplace_payload, payload):
            for runner, rc, _out, err in _run_resolve_entrypoints(
                payload=tgt, copilot=copilot, durable=durable, project=None, env=env,
            ):
                assert rc != 0, f"{runner} accepted non-finite constant {const_tok} ({tgt})"

    # 6. Null extraKnownMarketplaces is treated as no declaration (directory identity) in BOTH Python
    #    and Bash, while other non-object values (e.g. array) are rejected in BOTH.
    _write_json(sp, {"extraKnownMarketplaces": None})
    for runner, rc, out, err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc == 0, f"{runner} failed on extraKnownMarketplaces: null: {err}"
        assert json.loads(out)["source"]["kind"] == "directory", runner
    _write_json(sp, {"extraKnownMarketplaces": []})
    for runner, rc, _out, _err in _run_resolve_entrypoints(
        payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
    ):
        assert rc != 0, f"{runner} accepted non-object extraKnownMarketplaces: []"


def test_bash_single_capped_ledger_read_fallback_reuse_and_launch_comparison(
    tmp_path: Path,
) -> None:
    """Bash reads the rollback ledger once via a single capped read returning only the matching
    profile, reuses that result in the no-prior checkout fallback, and resolves unstamped,
    stamped, stamped+checkout, and near-limit ledger profiles reproducibly."""
    import subprocess
    import time

    bash = _find_git_bash_on_windows() if os.name == "nt" else "bash"
    if bash is None:
        pytest.skip("Git Bash >= 4.4 not available on this Windows host")

    copilot, payload, project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    git_checkout = {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}}
    sp = copilot / "settings.json"
    sp_key = os.path.normcase(os.path.normpath(str(sp.resolve())))
    ledger = durable / "agent-worktrees" / "promoted-user-marketplace.json"

    def to_sh(p: Path) -> str:
        if os.name != "nt":
            return str(p.resolve())
        return subprocess.run(
            [bash, "--noprofile", "--norc", "-c", 'cygpath -u -- "$1"', "_", str(p.resolve())],
            capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
        ).stdout.strip()

    child_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("COPILOT_EXTENSIONS_") and k != "COPILOT_PLUGIN_ROOT"
    }
    child_env.update(env)
    if os.name == "nt":
        child_env["HOME"] = to_sh(Path(env["HOME"]))

    # 1. Verify fallback reuse: with had_prior=False + project checkout, in-place resolution calls
    #    resolve_standing_main_logical_source exactly ONCE (never repeating the ledger lookup).
    _write_json(sp, {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    _write_json(project / ".github" / "copilot" / "settings.json", {"extraKnownMarketplaces": {"copilot-extensions": git_checkout}})
    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": str(sp.resolve()), "had_prior": False,
                    "prior_value": None, "stamped_value": stamped, "pending": False,
                }
            },
        },
    )
    count_file = tmp_path / "ledger-call-count.txt"
    sh_src = (LIB / "installation-context.sh").read_text(encoding="utf-8")
    marker = "resolve_standing_main_logical_source() {\n"
    assert marker in sh_src
    instrumented = tmp_path / "instrumented-ic.sh"
    instrumented.write_text(
        sh_src.replace(
            marker,
            f'{marker}    printf "1\\n" >> "{to_sh(count_file)}"\n',
            1,
        ),
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "json-query.awk").write_bytes((LIB / "json-query.awk").read_bytes())
    (tmp_path / "guest-environment.sh").write_bytes((LIB / "guest-environment.sh").read_bytes())
    traced = subprocess.run(
        [
            bash, to_sh(instrumented), "resolve",
            "--payload-root", to_sh(inplace_payload), "--plugin-id", "agent-worktrees",
            "--copilot-home", to_sh(copilot), "--durable-home", to_sh(durable),
            "--project-root", to_sh(project),
        ],
        env=child_env, capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    assert traced.returncode == 0, traced.stderr
    assert json.loads(traced.stdout)["source"]["kind"] == "git"
    assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1

    # 2. Reproducible cold/warm launch comparison across unstamped, stamped, stamped+checkout,
    #    and near-limit (~60 KiB) multi-profile ledger.
    def measure(target: Path, proj: Path | None) -> tuple[float, float, dict[str, Any]]:
        cmd = [
            bash, to_sh(LIB / "installation-context.sh"), "resolve",
            "--payload-root", to_sh(target), "--plugin-id", "agent-worktrees",
            "--copilot-home", to_sh(copilot), "--durable-home", to_sh(durable),
        ]
        if proj is not None:
            cmd.extend(["--project-root", to_sh(proj)])
        t0 = time.perf_counter()
        r1 = subprocess.run(cmd, env=child_env, capture_output=True, text=True, encoding="utf-8", check=True, timeout=120)
        cold = time.perf_counter() - t0
        t1 = time.perf_counter()
        r2 = subprocess.run(cmd, env=child_env, capture_output=True, text=True, encoding="utf-8", check=True, timeout=120)
        warm = time.perf_counter() - t1
        d1, d2 = json.loads(r1.stdout), json.loads(r2.stdout)
        assert d1 == d2
        return cold, warm, d2

    # Unstamped
    _write_json(sp, {"extraKnownMarketplaces": {"copilot-extensions": gh_prior}})
    ledger.unlink()
    c_un, w_un, d_un = measure(payload, None)
    assert d_un["source"]["canonical"] == "github:thomasmichon/copilot-extensions"

    # Stamped (1 profile)
    _write_json(sp, {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace", "version": 1,
            "entries": {sp_key: {"settings_path": str(sp.resolve()), "had_prior": False, "prior_value": None, "stamped_value": stamped, "pending": False}},
        },
    )
    c_st, w_st, d_st = measure(inplace_payload, None)
    assert d_st["source"]["canonical"] == "github:thomasmichon/copilot-extensions"

    # Stamped + checkout (no prior user entry -> checkout fallback)
    c_co, w_co, d_co = measure(inplace_payload, project)
    assert d_co["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions"

    # Near-limit (~60 KiB) multi-profile ledger
    big_entries: dict[str, object] = {}
    i = 0
    while len(json.dumps({"schema": "copilot-extensions.promoted-user-marketplace", "version": 1, "entries": big_entries})) < 58_000:
        other = tmp_path / f"near-limit-profile-{i:04d}" / "settings.json"
        other_key = os.path.normcase(os.path.normpath(str(other.resolve())))
        big_entries[other_key] = {
            "settings_path": str(other.resolve()), "had_prior": True,
            "prior_value": gh_prior, "stamped_value": stamped, "pending": False,
        }
        i += 1
    big_entries[sp_key] = {
        "settings_path": str(sp.resolve()), "had_prior": False,
        "prior_value": None, "stamped_value": stamped, "pending": False,
    }
    big_raw = (json.dumps({"schema": "copilot-extensions.promoted-user-marketplace", "version": 1, "entries": big_entries}) + "\n").encode("utf-8")
    assert 58_000 <= len(big_raw) <= 65_536, len(big_raw)
    ledger.write_bytes(big_raw)
    c_big, w_big, d_big = measure(inplace_payload, project)
    assert d_big["source"]["canonical"] == "git:https://github.com/ThomasMichon/copilot-extensions"
    print(
        f"bash_resolve_bench unstamped=({c_un:.3f}s/{w_un:.3f}s) "
        f"stamped=({c_st:.3f}s/{w_st:.3f}s) "
        f"stamped_checkout=({c_co:.3f}s/{w_co:.3f}s) "
        f"near_limit_{len(big_raw)}B=({c_big:.3f}s/{w_big:.3f}s)"
    )
    ceiling = 120.0 if os.name == "nt" else 15.0
    assert max(c_un, w_un, c_st, w_st, c_co, w_co, c_big, w_big) < ceiling
    # Near-limit ledger and checkout fallback reuse must stay near stamped warm latency.
    assert w_big <= max(w_st * 2.0, w_st + 5.0)
    assert w_co <= max(w_st * 2.0, w_st + 5.0)


def test_nested_ledger_verifies_embedded_settings_path_in_python_and_bash(
    tmp_path: Path, context_module: _PayloadModule,
) -> None:
    """Nested ledger entries whose embedded settings_path differs from the map key or is relative
    must be rejected in BOTH Python and Bash, while matching absolute paths resolve."""
    copilot, payload, _project, durable, main_mp, env = _seed_standing_main_fixture(tmp_path)
    inplace_payload = main_mp / "plugins" / "agent-worktrees"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp = copilot / "settings.json"
    _write_json(sp, {"extraKnownMarketplaces": {"copilot-extensions": stamped}})
    sp_key = os.path.normcase(os.path.normpath(os.path.abspath(str(sp))))
    other_sp = tmp_path / "other-profile" / ".copilot" / "settings.json"
    fork_prior = {"source": {"source": "github", "repo": "ExampleOrg/copilot-extensions"}}
    ledger = durable / "agent-worktrees" / "promoted-user-marketplace.json"

    for bad_path in (str(other_sp), "relative/settings.json", str(copilot / ".." / ".copilot" / "settings.json")):
        _write_json(
            ledger,
            {
                "schema": "copilot-extensions.promoted-user-marketplace",
                "version": 1,
                "entries": {
                    sp_key: {
                        "settings_path": bad_path,
                        "had_prior": True,
                        "prior_value": fork_prior,
                        "stamped_value": stamped,
                        "pending": False,
                    },
                },
            },
        )
        for tgt in (payload, inplace_payload):
            for runner, rc, out, err in _run_resolve_entrypoints(
                payload=tgt, copilot=copilot, durable=durable, project=None, env=env,
            ):
                assert rc == 0, f"{runner} failed on mismatched settings_path {bad_path!r}: {err}"
                assert json.loads(out)["source"]["kind"] == "directory", (runner, bad_path, out)

    _write_json(
        ledger,
        {
            "schema": "copilot-extensions.promoted-user-marketplace",
            "version": 1,
            "entries": {
                sp_key: {
                    "settings_path": str(sp),
                    "had_prior": True,
                    "prior_value": fork_prior,
                    "stamped_value": stamped,
                    "pending": False,
                },
            },
        },
    )
    for tgt in (payload, inplace_payload):
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=tgt, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed on matching settings_path: {err}"
            assert json.loads(out)["source"]["canonical"] == "github:exampleorg/copilot-extensions", runner

    # Edited user entry keeping mirror path but overriding kind or canonical must NOT substitute
    # ledger upstream identity in either Python or Bash.
    other_dir = (tmp_path / "other-mirror").as_posix()
    for edited_src in (
        {"source": "directory", "path": main_mp.as_posix(), "canonical": f"directory:{other_dir}"},
        {"source": "directory", "path": main_mp.as_posix(), "kind": "github", "repo": "AnotherOrg/copilot-extensions"},
    ):
        _write_json(sp, {"extraKnownMarketplaces": {"copilot-extensions": {"source": edited_src}}})
        for runner, rc, out, err in _run_resolve_entrypoints(
            payload=inplace_payload, copilot=copilot, durable=durable, project=None, env=env,
        ):
            assert rc == 0, f"{runner} failed on edited source {edited_src!r}: {err}"
            assert json.loads(out)["source"]["kind"] == "directory", (runner, edited_src, out)



