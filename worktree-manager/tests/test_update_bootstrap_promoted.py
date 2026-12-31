"""Regression tests for legacy engine_repair with a local promoted-footprint override."""

from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path

import pytest

from worktree_manager import application_footprints, promoted_footprint, runtime_source_config
from worktree_manager import runtime_source_prepare, runtime_source_repair, self_install, update_bootstrap

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_PREPARER = _REPO_ROOT / "tools" / "prepare_runtime_source.py"


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _rw_lock_free(footprint_root: Path) -> bool:
    lock_path = footprint_root.parent / f".{footprint_root.name}.rw.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 1 << 30, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return True
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                return False
            raise
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def _make_local_promoted_footprint(
    root: Path,
    *,
    include_agent_worktrees: bool = True,
    marketplace_rel: str = "marketplace",
    generation_rel: str | None = None,
    package_version: str = "1.47.4-dev1",
    extra_source_marker: str = "promoted-v1",
) -> Path:
    content_root = root / generation_rel if generation_rel else root
    marketplace = root / marketplace_rel
    plugins: list[dict[str, str]] = []
    if include_agent_worktrees:
        aw_dir = marketplace / "plugins" / "agent-worktrees"
        _write_json(
            aw_dir / "plugin.json",
            {"name": "agent-worktrees", "version": package_version, "runtimeScope": "universal"},
        )
        (aw_dir / "pyproject.toml").write_text(
            f'[project]\nname = "agent-worktrees"\nversion = "{package_version}"\n',
            encoding="utf-8",
        )
        marker = aw_dir / "src" / "agent_worktrees" / "_promoted_payload.py"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f'MARKER = "{extra_source_marker}"\n', encoding="utf-8")
        vrs = aw_dir / "scripts" / "versioned_runtime_source.py"
        vrs.parent.mkdir(parents=True, exist_ok=True)
        vrs.write_text(
            'SOURCE_PIN_ENV = "COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN"\n',
            encoding="utf-8",
        )
        script = aw_dir / "scripts" / ("install.ps1" if os.name == "nt" else "install.sh")
        script.write_text(
            "#!/usr/bin/env bash\n# AGENT_WORKTREES_TARGETED_UPDATE\nexit 0\n",
            encoding="utf-8",
        )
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
    incumbent_payload.mkdir(parents=True, exist_ok=True)
    runtime_root = tmp_path / ".agent-worktrees"
    (runtime_root / "bin").mkdir(parents=True, exist_ok=True)
    sdk = tmp_path / "sdk"
    sdk.mkdir(parents=True, exist_ok=True)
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
    monkeypatch.setattr(runtime_source_prepare, "preparer", lambda: _REAL_PREPARER)
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path / ".worktree-manager")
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


def test_legacy_engine_repair_holds_real_lease_stages_source_qualified_identity_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy engine_repair holds a real rw lease, stages source-qualified identity for same-version content, and verifies."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    footprint = _make_local_promoted_footprint(
        tmp_path / "local-promoted", package_version="1.47.4-dev1", extra_source_marker="new-content",
    )
    _write_json(
        home / ".copilot-extensions" / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(footprint),
        },
    )
    source, incumbent_payload, runtime_root = _stub_legacy_incumbent(monkeypatch, tmp_path)
    # Incumbent runtime already has plain 1.47.4-dev1 with different content (main release).
    (runtime_root / "current-version").write_text("1.47.4-dev1\n", encoding="utf-8")
    (runtime_root / "versions" / "1.47.4-dev1").mkdir(parents=True, exist_ok=True)

    observed: dict[str, object] = {}
    verified_calls: list[tuple[Path, str | None]] = []

    def _fake_invoke(
        installation: update_bootstrap._Installation, action: str, env: dict[str, str]
    ) -> int:
        observed["action"] = action
        observed["payload"] = installation.payload
        observed["artifact"] = installation.artifact
        observed["source_pin"] = installation.source_pin
        observed["lock_free_during_invoke"] = _rw_lock_free(footprint)
        observed["override_env"] = env.get(promoted_footprint.OVERRIDE_ENV)
        assert installation.artifact is not None
        assert (installation.artifact / "runtime-source.json").is_file()
        assert (installation.artifact / "src" / "agent_worktrees" / "_promoted_payload.py").is_file()
        # Original promoted marketplace must remain untouched (no runtime-source.json written there).
        assert not (
            footprint / "marketplace" / "plugins" / "agent-worktrees" / "runtime-source.json"
        ).exists()
        return 0

    def _record_verify(root: Path, pin: str | None) -> None:
        verified_calls.append((root, pin))

    monkeypatch.setattr(update_bootstrap, "_invoke", _fake_invoke)
    monkeypatch.setattr(runtime_source_repair, "verify_engine", _record_verify)

    result = update_bootstrap._repair_installation(source)
    assert result.exit_code == 0
    assert observed["action"] == "update"
    assert observed["payload"] == incumbent_payload
    assert observed["lock_free_during_invoke"] is False
    assert _rw_lock_free(footprint) is True
    assert observed["override_env"] == str(footprint)
    assert result.environment is not None
    assert result.environment.get(promoted_footprint.OVERRIDE_ENV) == str(footprint)

    # Runtime identity is source-qualified and distinct from incumbent plain 1.47.4-dev1!
    raw_pin = observed["source_pin"]
    assert isinstance(raw_pin, str)
    pin_doc = json.loads(raw_pin)
    assert pin_doc["runtime_version"].startswith("1.47.4-dev1+source." + "a" * 40 + ".")
    assert pin_doc["runtime_version"] != "1.47.4-dev1"
    assert pin_doc["runtime_source"]["source_commit"] == "a" * 40
    assert pin_doc["runtime_source"]["source_tree"] == "b" * 40
    assert verified_calls == [(runtime_root, raw_pin)]

    # If the lease provider (preparer) is unavailable, legacy repair MUST fail closed instead of running unleased!
    monkeypatch.setattr(
        runtime_source_prepare,
        "preparer",
        lambda: (_ for _ in ()).throw(ValueError("preparer unavailable")),
    )
    invoked_unleased = False

    def _should_not_invoke(*_args: object, **_kwargs: object) -> int:
        nonlocal invoked_unleased
        invoked_unleased = True
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", _should_not_invoke)
    res_unleased = update_bootstrap._repair_installation(source)
    assert res_unleased.exit_code == 1
    assert invoked_unleased is False


def test_legacy_engine_repair_supports_generation_layout_and_fails_closed_when_plugin_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    # 1. Generation layout holds both footprint & generation leases and stages gen-2 agent-worktrees.
    gen_fp = _make_local_promoted_footprint(
        tmp_path / "gen-promoted",
        marketplace_rel="generations/gen-2/marketplace",
        generation_rel="generations/gen-2",
        extra_source_marker="gen-2-marker",
    )
    monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(gen_fp))
    source, _incumbent, _root = _stub_legacy_incumbent(monkeypatch, tmp_path)
    seen_markers: list[str] = []
    lock_free_inside: list[bool] = []

    def _record_artifact(
        inst: update_bootstrap._Installation, _action: str, _env: dict[str, str]
    ) -> int:
        assert inst.artifact is not None
        seen_markers.append(
            (inst.artifact / "src" / "agent_worktrees" / "_promoted_payload.py").read_text(encoding="utf-8")
        )
        lock_free_inside.append(_rw_lock_free(gen_fp))
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", _record_artifact)
    monkeypatch.setattr(runtime_source_repair, "verify_engine", lambda _r, _p: None)
    res_gen = update_bootstrap._repair_installation(source)
    assert res_gen.exit_code == 0
    assert lock_free_inside == [False]
    assert _rw_lock_free(gen_fp) is True
    assert seen_markers == ['MARKER = "gen-2-marker"\n']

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
    """Isolated COPILOT_HOME, DISABLE env, and explicit/automatic namespaced cells never abort on invalid host override."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # Point host override at a broken/raw-source directory to prove ALL suppressed/cell paths never validate it!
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

    # 4. Automatic config-selected namespaced cell (refreshed.context != None) with INVALID host override bad_fp
    #    discovers the cell BEFORE validating the override and succeeds without touching bad_fp!
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    cell_src, _inc, _rt = _stub_legacy_incumbent(
        monkeypatch, tmp_path / "cell-case", context=str(tmp_path / "cell" / "install.json")
    )
    seen.clear()
    res_auto_cell = update_bootstrap._repair_installation(cell_src)
    assert res_auto_cell.exit_code == 0
    assert seen == [None]
    assert res_auto_cell.environment is not None
    assert promoted_footprint.OVERRIDE_ENV not in res_auto_cell.environment

    # 5. Directory traversal error during staging copy MUST fail closed instead of hashing a partial copy.
    src_tree = tmp_path / "walk-err-src"
    (src_tree / "sub").mkdir(parents=True)
    orig_walk = os.walk

    def _failing_walk(
        top: object, *, topdown: bool = True, onerror: object = None, followlinks: bool = False
    ) -> object:
        if callable(onerror):
            onerror(PermissionError("unreadable subtree"))
        return orig_walk(str(top), topdown=topdown, followlinks=followlinks)

    monkeypatch.setattr(os, "walk", _failing_walk)
    with pytest.raises(PermissionError, match="unreadable subtree"):
        update_bootstrap._copy_ordinary_tree(src_tree, tmp_path / "walk-err-dst")
