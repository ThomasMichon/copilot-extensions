"""Regression tests for legacy engine_repair with a local promoted-footprint override."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path

import pytest

from worktree_manager import application_footprints, promoted_footprint, runtime_source_config
from worktree_manager import runtime_source_prepare, update_bootstrap


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_local_promoted_footprint(
    root: Path,
    *,
    include_agent_worktrees: bool = True,
    marketplace_rel: str = "marketplace",
    generation_rel: str | None = None,
) -> Path:
    content_root = root / generation_rel if generation_rel else root
    marketplace = root / marketplace_rel
    plugins: list[dict[str, str]] = []
    if include_agent_worktrees:
        aw_dir = marketplace / "plugins" / "agent-worktrees"
        _write_json(
            aw_dir / "plugin.json",
            {"name": "agent-worktrees", "version": "1.47.4-dev1", "runtimeScope": "universal"},
        )
        script = aw_dir / "scripts" / ("install.ps1" if os.name == "nt" else "install.sh")
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        plugins.append({"name": "agent-worktrees", "source": "./plugins/agent-worktrees"})
    else:
        other_dir = marketplace / "plugins" / "agent-bridge"
        _write_json(
            other_dir / "plugin.json",
            {"name": "agent-bridge", "version": "0.22.10-dev1", "runtimeScope": "universal"},
        )
        plugins.append({"name": "agent-bridge", "source": "./plugins/agent-bridge"})
    _write_json(
        marketplace / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": plugins},
    )
    (content_root / "apps" / "agent-worktrees").mkdir(parents=True, exist_ok=True)
    (content_root / "wheels").mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = {
        "schema": "copilot-extensions.promoted-footprint",
        "version": 1,
        "kind": "local-promotion",
        "source_commit": "a" * 40,
        "source_tree": "b" * 40,
        "marketplace_dir": marketplace_rel,
        "wheels_dir": f"{generation_rel}/wheels" if generation_rel is not None else "wheels",
        "apps": ["agent-worktrees"],
    }
    if generation_rel is not None:
        manifest["generation_dir"] = generation_rel
    _write_json(root / "promoted-footprint.json", manifest)
    if generation_rel is not None:
        gen_manifest = dict(manifest)
        gen_manifest.pop("generation_dir", None)
        gen_manifest["marketplace_dir"] = Path(marketplace_rel).relative_to(generation_rel).as_posix()
        gen_manifest["wheels_dir"] = "wheels"
        _write_json(content_root / "promoted-footprint.json", gen_manifest)
    return root


def _stub_legacy_incumbent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, context: str | None = None
) -> tuple[Path, Path, Path]:
    source = tmp_path / "source"
    source.mkdir(parents=True, exist_ok=True)
    incumbent_payload = tmp_path / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    incumbent_payload.mkdir(parents=True)
    runtime_root = tmp_path / ".agent-worktrees"
    (runtime_root / "bin").mkdir(parents=True)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    identity = {
        "installationId": "id-1",
        "pluginId": "agent-worktrees",
        "mode": "legacy",
        "runtimeRoot": str(runtime_root),
        "sourceFingerprint": "sha256:abc",
        "environment": {"platform": "posix"},
    }
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "legacy")
    monkeypatch.setattr(runtime_source_config, "require_marketplace", lambda: None)
    monkeypatch.setattr(
        update_bootstrap,
        "_refresh_source",
        lambda _s, _env, **_kw: update_bootstrap._RefreshedSource(identity, incumbent_payload, context),
    )
    monkeypatch.setattr(
        update_bootstrap,
        "_incumbent",
        lambda _s, _env, payload: update_bootstrap._Installation(runtime_root, payload, identity, sdk),
    )
    return source, incumbent_payload, runtime_root


def test_legacy_engine_repair_uses_leased_local_promoted_artifact_and_pins_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy engine_repair supplies promoted agent-worktrees as artifact while holding its read lease."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    footprint = _make_local_promoted_footprint(tmp_path / "local-promoted")
    _write_json(
        home / ".copilot-extensions" / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(footprint),
        },
    )
    source, incumbent_payload, _root = _stub_legacy_incumbent(monkeypatch, tmp_path)

    lease_active = False
    observed: dict[str, object] = {}

    orig_lease = runtime_source_prepare.resolve_leased_promoted_override

    @contextmanager
    def _tracking_lease(tool: Path | None, **kwargs: object) -> Iterator[tuple[Path, dict[str, object], Path] | None]:
        nonlocal lease_active
        with orig_lease(None, **kwargs) as leased:  # type: ignore[arg-type]
            lease_active = leased is not None
            try:
                yield leased
            finally:
                lease_active = False

    monkeypatch.setattr(runtime_source_prepare, "resolve_leased_promoted_override", _tracking_lease)

    def _fake_invoke(
        installation: update_bootstrap._Installation, action: str, env: dict[str, str]
    ) -> int:
        observed["action"] = action
        observed["payload"] = installation.payload
        observed["artifact"] = installation.artifact
        observed["lease_active_during_invoke"] = lease_active
        observed["override_env"] = env.get(promoted_footprint.OVERRIDE_ENV)
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", _fake_invoke)

    result = update_bootstrap._repair_installation(source)
    assert result.exit_code == 0
    assert observed["action"] == "update"
    assert observed["payload"] == incumbent_payload
    assert observed["artifact"] == (
        footprint / "marketplace" / "plugins" / "agent-worktrees"
    ).resolve()
    assert observed["lease_active_during_invoke"] is True
    assert observed["override_env"] == str(footprint)
    assert result.environment is not None
    assert result.environment.get(promoted_footprint.OVERRIDE_ENV) == str(footprint)
    assert lease_active is False


def test_legacy_engine_repair_supports_generation_layout_and_fails_closed_when_plugin_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    # 1. Generation layout resolves generations/gen-2/marketplace/plugins/agent-worktrees.
    gen_fp = _make_local_promoted_footprint(
        tmp_path / "gen-promoted",
        marketplace_rel="generations/gen-2/marketplace",
        generation_rel="generations/gen-2",
    )
    monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(gen_fp))
    source, _incumbent, _root = _stub_legacy_incumbent(monkeypatch, tmp_path)
    seen_artifacts: list[Path | None] = []

    def _record_artifact(
        inst: update_bootstrap._Installation, _action: str, _env: dict[str, str]
    ) -> int:
        seen_artifacts.append(inst.artifact)
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", _record_artifact)
    res_gen = update_bootstrap._repair_installation(source)
    assert res_gen.exit_code == 0
    assert seen_artifacts == [
        (gen_fp / "generations" / "gen-2" / "marketplace" / "plugins" / "agent-worktrees").resolve()
    ]

    # 2. Promoted marketplace omitting agent-worktrees MUST fail closed (never fall back to stale installed-plugins).
    missing_fp = _make_local_promoted_footprint(
        tmp_path / "missing-aw", include_agent_worktrees=False,
    )
    monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(missing_fp))
    invoked = False

    def _should_not_run(*_args: object, **_kwargs: object) -> int:
        nonlocal invoked
        invoked = True
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", _should_not_run)
    res_missing = update_bootstrap._repair_installation(source)
    assert res_missing.exit_code == 1
    assert invoked is False


def test_legacy_engine_repair_respects_isolated_copilot_home_disable_env_and_namespaced_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated COPILOT_HOME, DISABLE env, and automatic/explicit namespaced cells do not use promoted artifact."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # Point host override at a broken/raw-source directory to prove suppressed paths never even read it!
    bad_fp = tmp_path / "raw-source"
    (bad_fp / ".changefiles").mkdir(parents=True)
    _write_json(
        home / ".copilot-extensions" / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(bad_fp),
        },
    )
    source, _incumbent, _root = _stub_legacy_incumbent(monkeypatch, tmp_path)
    seen: list[Path | None] = []

    def _record_invoke(
        inst: update_bootstrap._Installation, _action: str, _env: dict[str, str]
    ) -> int:
        seen.append(inst.artifact)
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", _record_invoke)

    # 1. Isolated COPILOT_HOME suppresses ambient host override without aborting on bad_fp.
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "isolated-copilot"))
    assert update_bootstrap._repair_installation(source).exit_code == 0
    assert seen == [None]

    # 2. Default COPILOT_HOME + DISABLE=1 suppresses host override.
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setenv(promoted_footprint.OVERRIDE_DISABLE_ENV, "1")
    seen.clear()
    assert update_bootstrap._repair_installation(source).exit_code == 0
    assert seen == [None]

    # 3. Explicit COPILOT_EXTENSIONS_CONTEXT suppresses host override even when bad_fp is invalid.
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "cell" / "install.json"))
    seen.clear()
    assert update_bootstrap._repair_installation(source).exit_code == 0
    assert seen == [None]

    # 4. Automatic config-selected namespaced cell (refreshed.context != None) preserves cell artifact=None.
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    valid_fp = _make_local_promoted_footprint(tmp_path / "valid-fp")
    _write_json(
        home / ".copilot-extensions" / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(valid_fp),
        },
    )
    cell_src, _inc, _rt = _stub_legacy_incumbent(
        monkeypatch, tmp_path / "cell-case", context=str(tmp_path / "cell" / "install.json")
    )
    seen.clear()
    res_auto_cell = update_bootstrap._repair_installation(cell_src)
    assert res_auto_cell.exit_code == 0
    assert seen == [None]
    assert res_auto_cell.environment is not None
    assert promoted_footprint.OVERRIDE_ENV not in res_auto_cell.environment
