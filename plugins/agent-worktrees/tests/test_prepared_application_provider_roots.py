"""E24 regression tests: PreparedApplication.selection and validate() with provider_roots."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees.update_runtime_application import PreparedApplication

ROOT = Path(__file__).resolve().parents[3]


def _make_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    component: str = "agent-dispatch",
    profile_roots: list[str] | None = None,
    profile_wheels: list[dict[str, Any]] | None = None,
    include_wheel_inputs: bool = True,
    explicit_provider_roots: object = None,
    include_provider_helper: bool = True,
) -> tuple[Path, Path, Path, dict[str, Any]]:
    owner = tmp_path / "owner"
    artifact = tmp_path / "artifact"
    runtime = tmp_path / "runtime"
    owner.mkdir(parents=True)
    scripts = owner / "scripts"
    scripts.mkdir()
    for path in (ROOT / "libs/versioned-runtime").glob("versioned_runtime*.py"):
        shutil.copyfile(path, scripts / path.name)
    (owner / "plugin.json").write_text(
        json.dumps({"name": component, "version": "1.0.0", "runtimeScope": "universal"}),
        encoding="utf-8",
    )
    (owner / "pyproject.toml").write_text(
        f'[project]\nname = "{component}"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    shutil.copytree(owner, artifact)
    (artifact / "scripts/install_source.py").write_text(
        'APPLICATION_INSTALL_CONTRACT = '
        '{"schema": "copilot-extensions.prepared-application-install", "version": 1}\n',
        encoding="utf-8",
    )
    if include_provider_helper:
        (artifact / "scripts/installer_provider_roots.py").write_text("# marker\n", encoding="utf-8")

    helper = ROOT / "libs/versioned-runtime/versioned_runtime_source.py"
    spec = importlib.util.spec_from_file_location("_e24_source_fixture", helper)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    digest = module.assembly_hash(artifact)
    identity = module.SourceIdentity(
        component, "1.0.0", "a" * 40, "b" * 40, digest,
        module.runtime_version("1.0.0", "a" * 40, digest),
    )
    (artifact / "runtime-source.json").write_text(
        json.dumps(identity.document()), encoding="utf-8",
    )

    binding = {
        "roots": [f"{component}==1.0.0"] if profile_roots is None else profile_roots,
        "wheels": (
            [{"name": component, "selected_extras": []}]
            if profile_wheels is None
            else profile_wheels
        ),
    }
    construction: dict[str, Any] = {
        "identity": module.manifest_fields(identity),
        "runtime_version": identity.runtime_version + ".profile." + "e" * 16,
        "payload_hash": "9" * 64,
        "extras": [],
        "local_packages": [component],
    }
    if include_wheel_inputs:
        construction["wheel_inputs"] = {"lock_id": "sha256:" + "e" * 64, "binding": binding}
    if explicit_provider_roots is not None:
        construction["provider_roots"] = explicit_provider_roots

    application = tmp_path / "application"
    application.mkdir()
    (application / "application.json").write_text(
        json.dumps({"name": component, "module": component.replace("-", "_"), "construction": construction}),
        encoding="utf-8",
    )
    (tmp_path / "install-source.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.install-source",
            "version": 1,
            "kind": "main",
            "source_commit": identity.source_commit,
            "source_tree": identity.source_tree,
            "main_head": identity.source_commit,
            "projects": {
                component: {
                    "payload": "artifact",
                    "source": identity.document(),
                    "profile": "profile.json",
                    "wheel_inputs": "wheels",
                    "artifact": {},
                    "application": "application",
                }
            },
        }),
        encoding="utf-8",
    )
    return owner, artifact, runtime, construction


def test_e24_prepared_application_includes_empty_and_nonempty_provider_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PreparedApplication.selection matches install_source.py --native-inputs with provider_roots."""
    # Case 1: ordinary app with no extra provider roots (reproduces live E24 failure on agent-dispatch).
    owner, _artifact, runtime, _construction = _make_snapshot(tmp_path / "empty", monkeypatch)
    app = PreparedApplication(tmp_path / "empty", "agent-dispatch", "null")
    selected = json.loads(app.selection)
    assert selected["provider_roots"] == []

    monkeypatch.setattr(
        "agent_worktrees.update_runtime_target.application_profile",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=json.dumps(selected, sort_keys=True), stderr=""),
    )
    app.validate(owner, runtime, dict(os.environ))

    # Case 2: app with unconditional provider root + extras (and conditional marker root excluded).
    owner2, _artifact2, runtime2, _c2 = _make_snapshot(
        tmp_path / "providers",
        monkeypatch,
        component="agent-vault",
        profile_roots=[
            "agent-vault==1.0.0",
            "vault_provider[Keyring,Cli]==2.0.0",
            "optional-win==1.0.0; sys_platform == 'win32'",
        ],
        profile_wheels=[
            {"name": "agent-vault", "selected_extras": []},
            {"name": "vault-provider", "selected_extras": ["cli", "keyring"]},
            {"name": "optional-win", "selected_extras": []},
        ],
    )
    app2 = PreparedApplication(tmp_path / "providers", "agent-vault", "null")
    selected2 = json.loads(app2.selection)
    assert selected2["provider_roots"] == ["vault-provider[cli,keyring]"]

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=json.dumps(selected2, sort_keys=True), stderr=""),
    )
    app2.validate(owner2, runtime2, dict(os.environ))


def test_e24_validate_reports_mismatched_key_names_and_handles_legacy_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mismatch error reports differing/missing/extra keys; legacy helper without provider_roots stays compatible."""
    monkeypatch.setattr(
        "agent_worktrees.update_runtime_target.application_profile",
        lambda *_a, **_kw: None,
    )
    owner, _artifact, runtime, _c = _make_snapshot(tmp_path / "diff", monkeypatch)
    app = PreparedApplication(tmp_path / "diff", "agent-dispatch", "null")
    bad = json.loads(app.selection)
    bad["provider_roots"] = ["unexpected-provider"]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=json.dumps(bad, sort_keys=True), stderr=""),
    )
    with pytest.raises(ValueError, match=r"different selection \(differing=provider_roots\)"):
        app.validate(owner, runtime, dict(os.environ))

    # Current helper (installer_provider_roots.py present) omitting provider_roots must fail closed.
    missing = {k: v for k, v in json.loads(app.selection).items() if k != "provider_roots"}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=json.dumps(missing, sort_keys=True), stderr=""),
    )
    with pytest.raises(ValueError, match=r"different selection \(missing=provider_roots\)"):
        app.validate(owner, runtime, dict(os.environ))

    # Pre-#13510 helper (no installer_provider_roots.py) with empty provider_roots stays backward-compatible.
    owner_old, _artifact_old, runtime_old, _c_old = _make_snapshot(
        tmp_path / "legacy-helper", monkeypatch, include_provider_helper=False,
    )
    app_old = PreparedApplication(tmp_path / "legacy-helper", "agent-dispatch", "null")
    missing_old = {k: v for k, v in json.loads(app_old.selection).items() if k != "provider_roots"}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=json.dumps(missing_old, sort_keys=True), stderr=""),
    )
    app_old.validate(owner_old, runtime_old, dict(os.environ))


def test_e24_direct_provider_roots_in_construction_is_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit construction.provider_roots must be canonical normalized strings."""
    _make_snapshot(
        tmp_path / "ok", monkeypatch, include_wheel_inputs=False,
        explicit_provider_roots=["vault-provider[cli]"],
    )
    app = PreparedApplication(tmp_path / "ok", "agent-dispatch", "null")
    assert json.loads(app.selection)["provider_roots"] == ["vault-provider[cli]"]

    _make_snapshot(
        tmp_path / "bad", monkeypatch, include_wheel_inputs=False,
        explicit_provider_roots=["Vault_Provider"],
    )
    with pytest.raises(ValueError, match="non-canonical provider_roots"):
        PreparedApplication(tmp_path / "bad", "agent-dispatch", "null")
