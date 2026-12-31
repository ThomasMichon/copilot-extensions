"""Normal Manager admission accepts owned applications, not wrapper names alone."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
from types import SimpleNamespace
from typing import Any
import zipfile

import pytest

from agent_worktrees import control_plane_providers, manager_launcher_ownership, manager_recovery as recovery
from test_manager_recovery import adopted as adopted


_PACKAGE = "copilot-extensions-worktree-manager"


def _wheel(
    application: SimpleNamespace, *, name: str = _PACKAGE, version: str = "0.6.35.dev1",
    ref: str = "application-release",
) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "copilot_extensions_worktree_manager-0.6.35.dev1.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n",
        )
        archive.writestr(
            "worktree_manager/source_config.py",
            f"DEFAULT_REPO = {str(application.repo)!r}\nDEFAULT_REF = {ref!r}\n"
            "raise AssertionError('package source must not execute during admission')\n",
        )
    return output.getvalue()


def _record(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _write(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _application(
    adopted: SimpleNamespace, *, name: str = _PACKAGE, version: str = "0.6.35.dev1",
) -> SimpleNamespace:
    source_version = "0.6.35-dev1+source." + "a" * 40 + "." + "b" * 16
    content = _wheel(adopted, name=name, version=version)
    filename = "copilot_extensions_worktree_manager-0.6.35.dev1-py3-none-any.whl"
    binding = {
        "component": "worktree-manager",
        "release": {"identity": "source:" + "a" * 40, "sha256": "sha256:" + "b" * 64},
        "wheels": [{
            "name": _PACKAGE, "version": "0.6.35.dev1", "filename": filename,
            "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        }],
    }
    canonical = json.dumps(binding, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode("ascii")).hexdigest()
    generation = source_version + ".profile." + digest[:16]
    slot = adopted.root / "versions" / generation
    (slot / "wheels").mkdir(parents=True)
    adopted.slot = slot
    adopted.wheel = slot / "wheels" / filename
    adopted.wheel.write_bytes(content)
    (slot / "pyproject.toml").write_text(
        '[project]\nname="uv-application-copilot-extensions-worktree-manager"\n'
        'version="0.6.35-dev1"\n'
        'dependencies=["copilot-extensions-worktree-manager==0.6.35.dev1"]\n'
        '[tool.uv.sources]\n'
        'copilot-extensions-worktree-manager={path="wheels/'
        + adopted.wheel.name + '"}\n',
        encoding="utf-8",
    )
    source = {
        "schema": "copilot-extensions.runtime-source", "version": 1,
        "plugin": "worktree-manager", "package_version": "0.6.35-dev1",
        "source_commit": "a" * 40, "source_tree": "d" * 40,
        "assembly_hash": "b" * 64, "runtime_version": source_version,
    }
    _write(slot / "runtime-source.json", source)
    _write(slot / "application.json", {
        "name": "worktree-manager", "module": "worktree_manager.__main__:console_entry",
        "construction": {
            "identity": {"runtime_source": source, "runtime_version": source_version},
            "runtime_version": generation, "local_packages": [_PACKAGE],
            "wheel_inputs": {
                "lock_id": "sha256:" + digest,
                "binding": binding,
            },
        },
    })
    (adopted.root / "current-version").write_text(generation, encoding="utf-8")
    return adopted


@pytest.fixture
def application(adopted: SimpleNamespace) -> SimpleNamespace:
    return _application(adopted)


def test_normal_controller_reads_application_owned_source_without_executing_it(
    application: SimpleNamespace,
) -> None:
    selected = recovery.controller_selection()
    assert selected.adoption is not None
    source = selected.adoption.with_source()
    assert (source.repo, source.ref) == (str(application.repo), "application-release")
    assert application.wheel in dict(source.evidence)
    selected.verify()


def test_missing_card_still_requires_exact_root_bound_application_launcher(
    application: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: application.root)
    application.manifest.unlink()
    repo = Path(__file__).resolve().parents[3]
    canonical = repo / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    current = application.root.parent / canonical.name
    current.write_bytes(canonical.read_bytes() + b"\n# Build-local renderer revision.\n")
    monkeypatch.setattr(manager_launcher_ownership, "_trusted_application_renderer", lambda: current)
    render = runpy.run_path(str(canonical))["global_binstubs"]
    stubs = render("worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=application.root)
    body = stubs[application.stub.name].encode("utf-8")
    application.stub.write_bytes(body)

    selected = recovery.controller_selection()
    assert selected.adoption is not None
    selected.verify()
    application.manifest.write_text('{"provider":"worktree-manager"}', encoding="utf-8")
    selected.verify()
    application.stub.unlink()
    missing = recovery.controller_selection()
    assert missing.adoption is not None
    assert dict(missing.adoption.evidence)[application.stub] is None
    application.stub.write_bytes(body)

    def probe(fresh: recovery.Adoption, env: dict[str, str]) -> bool:
        return dict(fresh.evidence)[application.stub] == hashlib.sha256(body).hexdigest()

    monkeypatch.setattr(recovery, "_healthy", probe)
    repaired = recovery._verified_repaired_manager(missing.adoption, {})
    assert repaired is not None
    assert repaired.command == missing.adoption.command
    assert dict(missing.adoption.evidence)[application.stub] is None
    application.stub.write_bytes(body + b"\nforeign command\n")
    with pytest.raises(recovery.RecoveryRefused, match="does not belong|path is missing"):
        recovery.controller_selection()


def test_application_preserves_explicit_manager_source_configuration(application: SimpleNamespace) -> None:
    _config = application.root / "config.toml"
    _config.write_text('[source]\nref="explicit-pin"\n', encoding="utf-8")
    selected = recovery.adopted_manager()
    assert selected is not None
    source = selected.with_source()
    assert (source.repo, source.ref) == (str(application.repo), "explicit-pin")


def test_healthy_application_does_not_acquire_or_repair(
    application: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recovery, "_healthy", lambda *_args: True)
    monkeypatch.setattr(recovery, "_runtime_api", lambda: pytest.fail("healthy application was rebuilt"))
    result = recovery.recover()
    assert result["status"] == "current"
    assert result.adoption is not None and result.adoption.root == application.root
    assert not (application.root / ".installer-inputs").exists()


def test_standalone_profile_refresh_uses_verified_manager_without_a_card(
    application: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import config, installer, manager_launch_cli, registry_paths, update_integration

    application.manifest.unlink()
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: application.root)
    monkeypatch.setattr(recovery, "_healthy", lambda *_args: True)
    monkeypatch.setattr(installer, "reconcile_binstubs", lambda: {})
    monkeypatch.setattr(config, "project_name", lambda: "demo")
    monkeypatch.setattr(config, "project_dir", lambda _name: application.root)
    monkeypatch.setattr(config, "load_config", lambda *args, **kwargs: SimpleNamespace(machine="host"))
    monkeypatch.setattr(registry_paths, "installation_context", lambda: None)
    monkeypatch.setattr(
        manager_launch_cli, "_discover_control_plane_provider_manifests",
        lambda **_kwargs: pytest.fail("profile refresh re-discovered Manager after verification"),
    )
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["env"]["WORKTREE_MANAGER_ROOT"] == str(application.root)
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "schema": "copilot-extensions.terminal-profile-refresh",
            "version": 1, "status": "verified_current",
        }), "")

    monkeypatch.setattr(subprocess, "run", run)
    assert update_integration.finish(application.root, "windows", {})
    assert calls == [[str(application.stub), "refresh-profiles", "demo", "--machine", "host"]]


@pytest.mark.parametrize("change", [{"provider": ""}, {"provider": 123}, {"schema_version": 0}])
def test_legacy_recovery_keeps_canonical_card_advisory_after_refresh(
    adopted: SimpleNamespace, change: dict[str, object],
) -> None:
    original = _record(adopted.manifest)
    _write(adopted.manifest, {**original, **change})
    selected = recovery.controller_selection()
    assert selected.adoption is not None
    assert selected.adoption.advisory_cards == "canonical"
    assert adopted.manifest not in dict(selected.adoption.evidence)
    _write(adopted.manifest, original)
    selected.adoption.verify()
    selected.verify()
    _write(adopted.manifest, {**original, "provider": "alternate"})
    with pytest.raises(recovery.RecoveryRefused, match="provider selection changed"):
        selected.verify()


def test_cell_submission_and_recovery_share_the_legacy_root_on_an_application_profile(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import update_driver_cli

    home = Path(adopted.root).parent
    profile_root = home / ".copilot-extensions" / "apps" / "worktree-manager"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: profile_root)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(adopted.root / "cell-receipt.json"))
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    card = _record(adopted.manifest)
    _write(adopted.manifest, {**card, "provider_root": str(profile_root)})
    request = dict(update_driver_cli._request_context(controller=True, cwd=adopted.root))
    selected = recovery.controller_selection()
    assert selected.adoption is not None
    assert selected.adoption.root == Path(request["WORKTREE_MANAGER_ROOT"]) == adopted.root
    assert selected.adoption.command == (str(adopted.stub),)
    selected.verify()
    discovered = control_plane_providers._discover_control_plane_provider_manifests(directory=adopted.providers)
    assert not discovered["worktree-manager"].binding_unavailable

    original_stub = adopted.stub.read_bytes()
    renderer = Path(__file__).resolve().parents[3] / "libs/installer-engine/runtime_application_binstubs.py"
    render = runpy.run_path(str(renderer))["global_binstubs"]
    app_stub = render("worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=profile_root)
    adopted.stub.write_bytes(app_stub[adopted.stub.name].encode("utf-8"))
    discovered = control_plane_providers._discover_control_plane_provider_manifests(directory=adopted.providers)
    assert discovered["worktree-manager"].binding_unavailable
    assert not discovered["worktree-manager"].resident_picker_command
    with pytest.raises(recovery.RecoveryRefused, match="known launcher for the cell"):
        recovery.controller_selection()
    adopted.stub.write_bytes(original_stub)

    (adopted.providers / "alternate.json").write_text(
        json.dumps({**card, "provider": "alternate", "command": ["other"]}), encoding="utf-8-sig",
    )
    with pytest.raises(recovery.RecoveryRefused, match="Multiple control-plane providers"):
        recovery.controller_selection()
    with pytest.raises(ValueError, match="Multiple control-plane providers"):
        update_driver_cli._request_context(controller=True, cwd=adopted.root)


def test_application_layout_preserves_an_explicit_separate_manager_under_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps = tmp_path / ".copilot-extensions" / "apps"
    default = apps / "worktree-manager"
    separate = apps / "worktree-manager-canary"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: default)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(separate))
    assert control_plane_providers._registered_manager_root() == separate
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / ".worktree-manager"))
    assert control_plane_providers._registered_manager_root() == default


@pytest.mark.parametrize("explicit", [False, True])
def test_cardless_legacy_adoption_requires_an_owned_launcher(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(adopted.root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    adopted.manifest.unlink()
    if explicit:
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    selected = recovery.controller_selection()
    assert selected.adoption is not None
    assert selected.adoption.root == adopted.root
    assert selected.adoption.command == (str(adopted.stub),)
    selected.verify()
    adopted.stub.write_bytes(b"foreign launcher")
    if explicit:
        with pytest.raises(recovery.RecoveryRefused, match="not registered"):
            recovery.adopted_manager()
    else:
        assert recovery.adopted_manager() is None


def test_regenerated_card_does_not_replace_the_legacy_alias_binding(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    original = _record(adopted.manifest)
    alias = adopted.manifest.with_name("registered-manager.json")
    adopted.manifest.rename(alias)
    selected = recovery.controller_selection()
    assert selected.adoption is not None
    assert selected.adoption.advisory_cards == "legacy-alias"
    generated = {
        **original, "resident_picker": {
            "version": 1, "command": [str(adopted.stub), "--resident-picker"],
            "session": {"version": 1, "root": str(adopted.root)},
        },
    }
    _write(adopted.manifest, generated)
    selected.verify()
    assert alias in dict(selected.adoption.evidence)
    assert adopted.manifest not in dict(selected.adoption.evidence)
    _write(adopted.manifest, {**generated, "provider_root": str(adopted.root.parent / "other")})
    with pytest.raises(recovery.RecoveryRefused, match="Duplicate control-plane registration"):
        selected.verify()


def test_generated_legacy_card_can_disappear_during_adoption(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(adopted.root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    original = _record(adopted.manifest)
    _write(adopted.manifest, {
        **original, "resident_picker": {
            "version": 1, "command": [str(adopted.stub), "--resident-picker"],
            "session": {"version": 1, "root": str(adopted.root)},
        },
    })
    selected = recovery.controller_selection()
    assert selected.adoption is not None
    assert selected.adoption.advisory_cards == "canonical"
    assert adopted.manifest not in dict(selected.adoption.evidence)
    original_stub = adopted.stub.read_bytes()
    adopted.stub.write_bytes(b"foreign Manager launcher")
    monkeypatch.setattr(recovery, "_healthy", lambda *_args: pytest.fail("unverified launcher reached health probe"))
    with pytest.raises(recovery.RecoveryRefused, match="no attributable application or known launcher"):
        recovery.recover()
    adopted.stub.write_bytes(original_stub)
    adopted.manifest.unlink()
    selected.verify()


def test_unhealthy_application_is_not_repaired_with_a_raw_legacy_payload(
    application: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recovery, "_healthy", lambda *_args: False)
    monkeypatch.setattr(recovery, "_runtime_api", lambda: pytest.fail("raw recovery acquired runtime custody"))
    before = (application.root / "current-version").read_bytes()
    with pytest.raises(recovery.RecoveryRefused, match="requires prepared application inputs"):
        recovery.recover()
    assert (application.root / "current-version").read_bytes() == before
    assert not (application.root / ".installer-inputs").exists()


@pytest.mark.parametrize("dependency", [
    "another-package==0.6.35.dev1",
    "copilot-extensions-worktree-manager==0.6.34.dev1",
    "copilot-extensions-worktree-manager>=0.6.35.dev1",
])
def test_application_wrapper_requires_actual_locked_manager_dependency(
    application: SimpleNamespace, dependency: str,
) -> None:
    path = application.slot / "pyproject.toml"
    path.write_text(path.read_text().replace(_PACKAGE + "==0.6.35.dev1", dependency))
    with pytest.raises(recovery.RecoveryRefused, match="Manager application"):
        recovery.controller_selection()


@pytest.mark.parametrize(("name", "version"), [
    ("another-package", "0.6.35.dev1"), (_PACKAGE, "0.6.34.dev1"),
])
def test_application_checks_actual_wheel_metadata_not_just_wrapper_or_filename(
    adopted: SimpleNamespace, name: str, version: str,
) -> None:
    _application(adopted, name=name, version=version)
    with pytest.raises(recovery.RecoveryRefused, match="wheel metadata"):
        recovery.adopted_manager()


def test_changed_wheel_and_binding_cannot_keep_the_old_profile_identity(
    application: SimpleNamespace,
) -> None:
    content = _wheel(application, ref="changed-release")
    application.wheel.write_bytes(content)
    path = application.slot / "application.json"
    record = _record(path)
    record["construction"]["wheel_inputs"]["binding"]["wheels"][0]["sha256"] = (
        "sha256:" + hashlib.sha256(content).hexdigest()
    )
    _write(path, record)
    with pytest.raises(recovery.RecoveryRefused, match="binding differs from its profile lock"):
        recovery.adopted_manager()


@pytest.mark.parametrize("field", ["name", "component", "source", "local-packages"])
def test_application_checks_its_own_component_and_source_association(
    application: SimpleNamespace, field: str,
) -> None:
    path = application.slot / "application.json"
    record = _record(path)
    if field == "name":
        record["name"] = "another-component"
    elif field == "component":
        record["construction"]["wheel_inputs"]["binding"]["component"] = "another-component"
    elif field == "local-packages":
        record["construction"]["local_packages"] = _PACKAGE
    else:
        record["construction"]["identity"]["runtime_source"]["source_tree"] = "e" * 40
    _write(path, record)
    with pytest.raises(recovery.RecoveryRefused, match="owner or source identity"):
        recovery.adopted_manager()


def test_application_wheel_must_match_its_source_profile(application: SimpleNamespace) -> None:
    application.wheel.write_bytes(application.wheel.read_bytes() + b"changed")
    with pytest.raises(recovery.RecoveryRefused, match="source profile"):
        recovery.adopted_manager()


@pytest.mark.parametrize("member", ["application.json", "wheels/copilot_extensions_worktree_manager-0.6.35.dev1-py3-none-any.whl"])
def test_application_admission_keeps_its_original_metadata_and_wheel_evidence(
    application: SimpleNamespace, member: str,
) -> None:
    selected = recovery.adopted_manager()
    assert selected is not None
    path = application.slot.joinpath(*member.split("/"))
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(recovery.RecoveryRefused, match="changed"):
        selected.verify()


def test_wrong_legacy_package_is_still_refused(adopted: SimpleNamespace) -> None:
    (adopted.slot / "pyproject.toml").write_text(
        '[project]\nname="another-package"\nversion="0.6.35-dev1"\n',
        encoding="utf-8",
    )
    with pytest.raises(recovery.RecoveryRefused, match="another package"):
        recovery.adopted_manager()
