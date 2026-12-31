"""The normal updater repairs only its selected, already-adopted Manager."""

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace
import subprocess

import pytest
from agent_procutil import SyncProcessLaunchError

from agent_worktrees import config, control_plane_providers, manager_launch_cli as launch, manager_recovery as recovery


LEGACY_STUBS = {
    "worktree-manager.cmd": (
            "@echo off\r\nsetlocal\r\n"
            'set "PYTHONUTF8=1"\r\n'
            'if "%WORKTREE_MANAGER_ROOT%"=="" set "WORKTREE_MANAGER_ROOT=%USERPROFILE%\\.worktree-manager"\r\n'
            'set /p VER=<"%WORKTREE_MANAGER_ROOT%\\current-version"\r\n'
            'uv run --quiet --project "%WORKTREE_MANAGER_ROOT%\\versions\\%VER%" '
            "python -m worktree_manager %*\r\n"
    ),
    "worktree-manager": (
        "#!/usr/bin/env bash\n"
        "# worktree-manager binstub (versioned) \u2014 resolves the current-version marker.\n"
        "set -euo pipefail\n"
        'root="${WORKTREE_MANAGER_ROOT:-$HOME/.worktree-manager}"\n'
        'ver="$(cat "$root/current-version")"\n'
        'exec uv run --quiet --project "$root/versions/$ver" python -m worktree_manager "$@"\n'
    ),
    "worktree-manager.ps1": (
        "# worktree-manager binstub (versioned) \u2014 resolves the current-version marker.\n"
        "$env:PYTHONUTF8 = '1'\n"
        '$root = if ($env:WORKTREE_MANAGER_ROOT) { $env:WORKTREE_MANAGER_ROOT } '
        'else { Join-Path $env:USERPROFILE ".worktree-manager" }\n'
        '$ver = (Get-Content (Join-Path $root "current-version") -Raw).Trim()\n'
        '$slot = Join-Path (Join-Path $root "versions") $ver\n'
        "uv run --quiet --project $slot python -m worktree_manager @args\n"
    ),
}


def legacy_stub() -> tuple[str, str]:
    name = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    return name, LEGACY_STUBS[name]


@pytest.mark.parametrize("name,body", LEGACY_STUBS.items())
def test_published_legacy_launcher_fingerprints_are_owned(name: str, body: str) -> None:
    assert hashlib.sha256(body.encode("utf-8")).hexdigest() in recovery._OWNED_STUBS[name]
    edited = (body + "\necho edited\n").encode("utf-8")
    assert hashlib.sha256(edited).hexdigest() not in recovery._OWNED_STUBS[name]


@pytest.mark.parametrize("name,producer", [
    ("worktree-manager", "_sh_binstub"),
    ("worktree-manager.cmd", "_cmd_binstub"),
    ("worktree-manager.ps1", "_ps1_binstub"),
])
def test_current_generated_launcher_fingerprints_are_owned(
    monkeypatch: pytest.MonkeyPatch, name: str, producer: str,
) -> None:
    source = Path(__file__).resolve().parents[3] / "worktree-manager" / "src"
    monkeypatch.syspath_prepend(str(source))
    from worktree_manager import runtime_launchers

    assert Path(runtime_launchers.__file__).resolve() == (
        source / "worktree_manager" / "runtime_launchers.py"
    ).resolve()
    body = getattr(runtime_launchers, producer)().encode("utf-8")
    assert hashlib.sha256(body).hexdigest() in recovery._OWNED_STUBS[name]
    assert hashlib.sha256(body + b"\necho edited\n").hexdigest() not in recovery._OWNED_STUBS[name]


@pytest.fixture
def adopted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    home = tmp_path / "home"
    root = home / ".worktree-manager"
    slot = root / "versions" / "0.6.35-dev1"
    package = slot / "src" / "worktree_manager"
    package.mkdir(parents=True)
    repo = tmp_path / "selected-source"
    repo.mkdir()
    (slot / "pyproject.toml").write_text(
        '[project]\nname="copilot-extensions-worktree-manager"\nversion="0.6.35-dev1"\n',
    )
    (package / "source_config.py").write_text(
        f"DEFAULT_REPO = {str(repo)!r}\nDEFAULT_REF = 'selected-release'\n",
    )
    (root / "current-version").write_text(slot.name)
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    name, body = legacy_stub()
    stub = bin_dir / name
    stub.write_bytes(body.encode("utf-8"))
    providers = home / "providers"
    providers.mkdir()
    manifest = providers / "worktree-manager.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "provider": "worktree-manager", "command": [str(stub)],
        "minimum_version": "0.1.0-dev21", "provider_root": str(root),
    }))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", str(providers))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    monkeypatch.setattr(launch, "_core", lambda: SimpleNamespace())
    return SimpleNamespace(root=root, slot=slot, stub=stub, manifest=manifest, repo=repo, providers=providers)


def test_unadopted_host_is_untouched(adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    adopted.manifest.unlink()
    adopted.stub.unlink()
    monkeypatch.setattr(recovery, "_run", lambda *a, **k: pytest.fail("unadopted host executed a child"))
    assert recovery.recover() == {"status": "not-adopted"}
    assert (adopted.root / "current-version").read_text() == "0.6.35-dev1"


@pytest.mark.parametrize("registration_changed", [False, True])
def test_repaired_legacy_manager_is_rediscovered_at_its_custom_root(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, registration_changed: bool,
) -> None:
    root = adopted.root.with_name("custom-manager")
    adopted.root.rename(root)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    card = json.loads(adopted.manifest.read_text())
    card["provider_root"] = str(root)
    adopted.manifest.write_text(json.dumps(card))
    monkeypatch.setattr(control_plane_providers, "_registered_manager_root", lambda: adopted.root)
    monkeypatch.setattr(control_plane_providers, "_profile_manager_application_selected", lambda: False)
    original = recovery.adopted_manager()
    assert original is not None and original.root == root

    card.update(
        minimum_version=control_plane_providers._MANAGER_VERSION_FLOOR,
        resident_picker={
            "version": 1, "command": [str(adopted.stub), "--resident-picker"],
            "session": {"version": 1, "root": str(root)},
        },
    )
    adopted.manifest.write_text(json.dumps(card))

    def health(candidate: recovery.Adoption, env: dict[str, str]) -> bool:
        assert candidate.root == root and candidate.command == (str(adopted.stub),)
        assert env["WORKTREE_MANAGER_ROOT"] == str(root)
        assert "WORKTREE_MANAGER_ROOT" not in os.environ
        if registration_changed:
            card["provider"] = "other"
            adopted.manifest.write_text(json.dumps(card))
        return True

    monkeypatch.setattr(recovery, "_healthy", health)
    env = {"WORKTREE_MANAGER_ROOT": str(root)}
    if registration_changed:
        with pytest.raises(recovery.RecoveryRefused, match="selection changed"):
            recovery._verified_repaired_manager(original, env)
    else:
        repaired = recovery._verified_repaired_manager(original, env)
        assert repaired is not None and repaired.root == root


def test_selected_other_provider_is_not_manager_adoption(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = json.loads(adopted.manifest.read_text())
    data["provider"] = "other"
    adopted.manifest.write_text(json.dumps(data))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "other")
    assert recovery.recover() == {"status": "not-adopted"}


def test_legacy_registration_ignores_invalid_canonical_card_but_not_an_alternate(
    adopted: SimpleNamespace,
) -> None:
    alias = adopted.manifest.with_name("registered-manager.json")
    alias.write_bytes(adopted.manifest.read_bytes())
    adopted.manifest.write_text('{"provider":"worktree-manager "}', encoding="utf-8")
    selected = recovery.adopted_manager()
    assert selected is not None and selected.registrations == (alias.name,)
    adopted.manifest.write_text('{"provider":"alternate","schema_version":1,"command":["other"],'
                                '"minimum_version":"0.1.0"}', encoding="utf-8")
    with pytest.raises(recovery.RecoveryRefused, match="Multiple control-plane providers"):
        selected.verify()


def test_leftover_generated_card_does_not_enroll_an_uninstalled_manager(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = json.loads(adopted.manifest.read_bytes())
    card.update(resident_picker={
        "version": 1, "command": [str(adopted.stub), "--resident-picker"],
        "session": {"version": 1, "root": str(adopted.root)},
    })
    adopted.manifest.write_text(json.dumps(card), encoding="utf-8")
    (adopted.root / "current-version").unlink()
    adopted.stub.unlink()
    assert recovery.recover() == {"status": "not-adopted"}
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    with pytest.raises(recovery.RecoveryRefused):
        recovery.recover()


def _controller_integration(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> tuple[ModuleType, list[tuple[list[str], dict[str, str]]]]:
    from agent_worktrees import registry_paths, update_integration

    monkeypatch.setattr(launch, "_worktree_manager_root", lambda: adopted.root)
    monkeypatch.setattr(config, "project_name", lambda: "demo")
    monkeypatch.setattr(config, "project_dir", lambda name: adopted.root)
    monkeypatch.setattr(config, "load_config", lambda *a, **k: SimpleNamespace(machine="host"))
    monkeypatch.setattr(registry_paths, "installation_context", lambda: None)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], *, env: dict[str, str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, env))
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({
                "schema": "copilot-extensions.terminal-profile-refresh",
                "version": 1, "status": "verified_current",
            }), stderr="",
        )

    monkeypatch.setattr(subprocess, "run", run)
    return update_integration, calls


def test_controller_integration_refuses_foreign_selected_provider(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)
    data = json.loads(adopted.manifest.read_text())
    data["provider"] = "other"
    adopted.manifest.write_text(json.dumps(data))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "other")
    monkeypatch.setattr(
        integration.installer, "reconcile_binstubs", lambda: pytest.fail("foreign selection accepted"),
    )
    assert not integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert calls == []


@pytest.mark.parametrize("provider", ["worktree-manager", "other"])
def test_controller_integration_rechecks_absent_registration(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)
    data = json.loads(adopted.manifest.read_text())
    data["provider"] = provider
    adopted.manifest.unlink()
    launcher = adopted.stub.read_bytes()
    adopted.stub.unlink()

    def reconcile() -> dict[str, str]:
        adopted.stub.write_bytes(launcher)
        adopted.manifest.write_text(json.dumps(data))
        return {}

    monkeypatch.setattr(integration.installer, "reconcile_binstubs", reconcile)
    assert not integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert calls == []


def test_controller_integration_rechecks_root_when_unadopted(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)
    adopted.manifest.unlink()
    adopted.stub.unlink()

    def reconcile() -> dict[str, str]:
        monkeypatch.setattr(launch, "_worktree_manager_root", lambda: adopted.root.parent / "other")
        return {}

    monkeypatch.setattr(integration.installer, "reconcile_binstubs", reconcile)
    assert not integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert calls == []


def test_controller_integration_never_dispatches_replaced_provider(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)

    def reconcile() -> dict[str, str]:
        data = json.loads(adopted.manifest.read_text())
        data["command"] = ["replacement-manager"]
        adopted.manifest.write_text(json.dumps(data))
        return {}

    monkeypatch.setattr(integration.installer, "reconcile_binstubs", reconcile)
    assert not integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert calls == []


def test_controller_integration_rechecks_selected_provider(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)
    data = json.loads(adopted.manifest.read_text())
    data["provider"] = "other"
    (adopted.providers / "other.json").write_text(json.dumps(data))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")

    def reconcile() -> dict[str, str]:
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "other")
        return {}

    monkeypatch.setattr(integration.installer, "reconcile_binstubs", reconcile)
    assert not integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert calls == []


def test_controller_integration_rechecks_immediately_before_profile_dispatch(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)
    monkeypatch.setattr(integration.installer, "reconcile_binstubs", lambda: {})

    def load_config(*_args: object, **_kwargs: object) -> SimpleNamespace:
        data = json.loads(adopted.manifest.read_text())
        data["command"] = ["replacement-manager"]
        adopted.manifest.write_text(json.dumps(data))
        return SimpleNamespace(machine="host")

    monkeypatch.setattr(config, "load_config", load_config)
    assert not integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert calls == []


def test_controller_integration_dispatches_captured_provider(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration, calls = _controller_integration(adopted, monkeypatch)
    monkeypatch.setattr(integration.installer, "reconcile_binstubs", lambda: {})
    monkeypatch.setattr(
        launch, "_discover_control_plane_provider_manifests",
        lambda **k: {"worktree-manager": SimpleNamespace(
            command=("replacement-manager",), provider_root=str(adopted.root),
        )},
    )
    assert integration.finish(adopted.root, "windows", {}, manager_owned_by_controller=True)
    assert len(calls) == 1
    assert calls[0][0] == [str(adopted.stub), "refresh-profiles", "demo", "--machine", "host"]
    assert calls[0][1]["WORKTREE_MANAGER_ROOT"] == str(adopted.root)


def test_ambiguous_registration_refuses_before_acquisition(adopted: SimpleNamespace) -> None:
    data = json.loads(adopted.manifest.read_text())
    data["provider"] = "other"
    (adopted.providers / "other.json").write_text(json.dumps(data))
    with pytest.raises(recovery.RecoveryRefused, match="Multiple"):
        recovery.recover()


def test_registered_changed_launcher_is_admitted_without_historical_hash(adopted: SimpleNamespace) -> None:
    adopted.stub.write_text("older or damaged registered launcher")
    selected = recovery.adopted_manager()
    assert selected is not None
    assert selected.command == (str(adopted.stub),)
    selected.verify()


def test_manager_owns_source_selection_not_updater_marketplace(adopted: SimpleNamespace) -> None:
    config = adopted.root / "config.toml"
    config.write_text(f'[source]\nrepo={json.dumps(str(adopted.repo))}\nref="explicit-pin"\n')
    admission = recovery.adopted_manager()
    assert admission is not None
    snapshot = admission.with_source()
    assert snapshot.repo == str(adopted.repo) and snapshot.ref == "explicit-pin"
    config.write_text(config.read_text().replace("explicit-pin", "changed-pin"))
    with pytest.raises(recovery.RecoveryRefused, match="changed"):
        snapshot.verify()


def test_healthy_constructed_manager_never_acquires_source(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (adopted.root / "config.toml").write_text("malformed = [")
    monkeypatch.setattr(recovery, "_healthy", lambda *args: True)
    monkeypatch.setattr(recovery, "_runtime_api", lambda: pytest.fail("healthy Manager acquired custody/rebuilt"))
    assert recovery.recover() == {"status": "current"}
    assert not (adopted.root / ".installer-inputs").exists()


def test_registered_launcher_change_after_admission_is_refused(adopted: SimpleNamespace) -> None:
    selected = recovery.adopted_manager()
    assert selected is not None
    adopted.stub.write_bytes(adopted.stub.read_bytes() + b"\necho changed\n")
    with pytest.raises(recovery.RecoveryRefused, match="changed"):
        selected.verify()


def test_duplicate_provider_registration_is_not_silently_ignored(adopted: SimpleNamespace) -> None:
    (adopted.providers / "duplicate.json").write_bytes(adopted.manifest.read_bytes())
    with pytest.raises(recovery.RecoveryRefused, match="Duplicate"):
        recovery.adopted_manager()


def test_invalid_registration_is_not_silently_ignored(adopted: SimpleNamespace) -> None:
    (adopted.providers / "other.json").write_text("{")
    with pytest.raises(recovery.RecoveryRefused, match="Invalid"):
        recovery.adopted_manager()


def test_registration_added_during_health_refuses_success(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def health(*_args: object) -> bool:
        (adopted.providers / "new.json").write_bytes(adopted.manifest.read_bytes())
        return True

    monkeypatch.setattr(recovery, "_healthy", health)
    with pytest.raises(recovery.RecoveryRefused, match="registrations changed"):
        recovery.recover()


def test_selection_and_admission_evidence_use_the_same_bytes(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = recovery._slot

    def changing(root: Path, marker: bytes | None) -> Path | None:
        result = original(root, marker)
        (adopted.root / "current-version").write_text("different-slot")
        return result

    monkeypatch.setattr(recovery, "_slot", changing)
    with pytest.raises(recovery.RecoveryRefused, match="changed"):
        recovery.adopted_manager()


def test_source_snapshot_cannot_replace_an_admission_snapshot(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = adopted.root / "config.toml"
    config.write_text('[source]\nref="one"\n')
    admission = recovery.adopted_manager()
    assert admission is not None
    original = recovery._source

    def changing(root: Path, slot: Path | None) -> tuple[str, str, list[tuple[Path, str | None]]]:
        result = original(root, slot)
        config.write_text('[source]\nref="two"\n')
        return result

    monkeypatch.setattr(recovery, "_source", changing)
    with pytest.raises(recovery.RecoveryRefused, match="changed"):
        admission.with_source()


def test_prefix_health_does_not_substitute_for_registered_command(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    python = adopted.slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir()
    python.touch()
    (adopted.slot / ".install-complete.json").write_text("{}")
    bootstrap = adopted.slot / ".runtime-bootstrap" / "runtime_launcher.py"
    bootstrap.parent.mkdir()
    bootstrap.touch()
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(arguments: list[str], *, env: dict[str, str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, env))
        return subprocess.CompletedProcess(
            arguments, int(arguments[0] == str(adopted.stub)), "worktree-manager 0.6.35-dev1",
        )

    monkeypatch.setattr(recovery, "_run", run)
    admission = recovery.adopted_manager()
    assert admission is not None
    assert not recovery._healthy(admission, {})
    assert calls[-1][0] == [str(adopted.stub), "--version"]
    assert calls[-1][1]["UV_NO_SYNC"] == "1"


@pytest.mark.parametrize("failure", [
    SyncProcessLaunchError(OSError("interpreter is not executable")),
    subprocess.TimeoutExpired(["probe"], 30),
    recovery.RecoveryTimeout("settled probe timeout"),
])
@pytest.mark.parametrize("registered", [False, True])
def test_health_failure_classification_preserves_unsettled_errors(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failure: Exception, registered: bool,
) -> None:
    python = adopted.slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir()
    python.touch()
    (adopted.slot / ".install-complete.json").write_text("{}")
    bootstrap = adopted.slot / ".runtime-bootstrap" / "runtime_launcher.py"
    bootstrap.parent.mkdir()
    bootstrap.touch()

    def run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if not registered or arguments[0] == str(adopted.stub):
            raise failure
        return subprocess.CompletedProcess(arguments, 0, "worktree-manager 0.6.35-dev1")

    monkeypatch.setattr(recovery, "_run", run)
    admission = recovery.adopted_manager()
    assert admission is not None
    if os.name == "nt" and isinstance(failure, subprocess.TimeoutExpired):
        with pytest.raises(subprocess.TimeoutExpired):
            recovery._healthy(admission, {})
    else:
        assert not recovery._healthy(admission, {})


def test_health_cleanup_refusal_does_not_license_repair(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.installer_run import InstallerCleanupError

    monkeypatch.setattr(
        recovery, "_run",
        lambda *args, **kwargs: (_ for _ in ()).throw(InstallerCleanupError("unverified tree")),
    )
    with pytest.raises(InstallerCleanupError, match="unverified"):
        recovery._health_probe(["probe"], adopted.root, {})


@pytest.mark.skipif(os.name != "nt", reason="Windows Job admission error distinction")
def test_health_job_admission_os_error_does_not_license_repair(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = OSError("Job admission failed after process creation")

    def failed(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(recovery, "_run", failed)
    with pytest.raises(OSError) as caught:
        recovery._health_probe(["probe"], adopted.root, {})
    assert caught.value is failure


@pytest.mark.skipif(os.name != "nt", reason="Windows Job timeout classification")
def test_settled_windows_health_timeout_is_not_a_containment_refusal(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import installer_run

    monkeypatch.setattr(installer_run, "run_installer", lambda *args, **kwargs: SimpleNamespace(
        rc=None, status="timed out (deadline hit during build)",
    ))
    with pytest.raises(recovery.RecoveryTimeout):
        recovery._run(["probe"], cwd=adopted.root, env={}, timeout=30)


@pytest.fixture
def broken(adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(recovery, "_healthy", lambda *args: False)
    held: list[str] = []

    @contextmanager
    def retaining(root: Path, version: str) -> Iterator[Path]:
        held.append(version)
        try:
            yield root / "versions" / version
        finally:
            held.remove(version)

    monkeypatch.setattr(recovery, "_runtime_api", lambda: SimpleNamespace(
        _validate_dev_previous_version=lambda version: None,
        version_dir=lambda root, version: root / "versions" / version,
        retention_lease=retaining,
    ))
    adopted.held = held
    return adopted


def test_pin_without_canonical_adopter_stays_blocked_and_selected(
    broken: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert broken.held == ["0.6.35-dev1"]
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "a" * 40 if "rev-parse" in arguments else "")

    monkeypatch.setattr(recovery, "_run", run)
    with pytest.raises(recovery.RecoveryRefused, match="source/pin"):
        recovery.recover()
    assert (broken.root / "current-version").read_text() == "0.6.35-dev1"
    assert not broken.held
    assert not any("--recover-adopted" in args for args in calls)


def test_admission_failure_never_rewrites_selection(
    broken: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recovery, "_source_environment", lambda *args: (_ for _ in ()).throw(
        recovery.RecoveryRefused("credential admission failed"),
    ))
    monkeypatch.setattr(recovery, "_run", lambda *a, **k: pytest.fail("failed admission launched source"))
    with pytest.raises(recovery.RecoveryRefused, match="admission"):
        recovery.recover()
    assert (broken.root / "current-version").read_text() == "0.6.35-dev1"
    assert not broken.held


@pytest.mark.parametrize("changed_launcher", [False, True])
def test_staged_source_is_exactly_selected_ref_not_main(
    broken: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, changed_launcher: bool,
) -> None:
    if changed_launcher:
        broken.stub.write_bytes(b"damaged registered Manager command\n")
    calls: list[list[str]] = []
    environments: list[dict[str, str]] = []

    def run(
        arguments: list[str], *, cwd: Path, env: dict[str, str], **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        environments.append(env)
        if "checkout" in arguments:
            entry = cwd / "worktree-manager" / "scripts" / "runtime_install.py"
            entry.parent.mkdir(parents=True)
            entry.write_text("# --recover-adopted")
            (entry.parent.parent / "pyproject.toml").write_text(
                '[project]\nname="copilot-extensions-worktree-manager"\nversion="1.0.0"\n',
            )
        if "--recover-adopted" in arguments:
            return subprocess.CompletedProcess(arguments, 1, "constructor refused")
        if "--describe-recovery" in arguments:
            return subprocess.CompletedProcess(arguments, 0, json.dumps({
                "schema": "copilot-extensions.manager-recovery-entry",
                "version": 1, "provider": "worktree-manager",
            }))
        return subprocess.CompletedProcess(arguments, 0, "a" * 40 if "rev-parse" in arguments else "")

    monkeypatch.setattr(recovery, "_run", run)
    with pytest.raises(recovery.RecoveryRefused, match="constructor refused"):
        recovery.recover()
    fetch = next(args for args in calls if "fetch" in args)
    assert fetch[-2:] == [str(broken.repo), "selected-release"]
    assert "main" not in fetch
    environment = environments[calls.index(fetch)]
    git_config = {
        environment[f"GIT_CONFIG_KEY_{index}"]: environment[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(environment["GIT_CONFIG_COUNT"]))
    }
    assert git_config["core.fsmonitor"] == "false"
    assert git_config["core.hooksPath"].endswith("disabled-hooks")
    if os.name == "nt":
        assert git_config["core.longpaths"] == "true"
    constructor = next(args for args in calls if "--recover-adopted" in args)
    assert constructor[1:5] == ["-I", "-S", "-B", "-X"]
    assert (broken.root / "current-version").read_text() == "0.6.35-dev1"


@pytest.mark.parametrize("failed_operation", ["init", "fetch"])
def test_source_auth_use_requires_a_launched_fetch(
    broken: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failed_operation: str,
) -> None:
    used: list[str] = []
    monkeypatch.setattr(
        recovery, "_source_environment",
        lambda adoption, cwd, env: (env, lambda: used.append("fetch")),
    )

    def run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, int(failed_operation in arguments), "refused")

    monkeypatch.setattr(recovery, "_run", run)
    with pytest.raises(recovery.RecoveryRefused, match=f"source {failed_operation} failed"):
        recovery.recover()
    assert used == ([] if failed_operation == "init" else ["fetch"])
    assert (broken.root / "current-version").read_text() == "0.6.35-dev1"


def test_manager_auth_uses_its_source_and_records_fallback_use(
    adopted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import update_auth as auth, update_auth_context as context, update_events

    admission = recovery.adopted_manager()
    assert admission is not None
    selected = admission.with_source()
    sources: list[tuple[str, str, dict[str, object]]] = []
    results: list[tuple[object, dict[str, object]]] = []
    uses: list[dict[str, object]] = []

    def source(identity: str, url: str, **kwargs: object) -> SimpleNamespace:
        sources.append((identity, url, kwargs))
        return SimpleNamespace(id=identity)

    item = SimpleNamespace(
        source=SimpleNamespace(id="manager-recovery"),
        summary=lambda: {"id": "manager-recovery", "required": True, "status": "fixable_by_fallback"},
    )
    report = SimpleNamespace(results=[item])
    overlay = SimpleNamespace(
        denies=set(), applies_to={"manager-recovery"},
        environment=lambda env: {**env, "FIXTURE_AUTH_ROUTE": "manager"},
    )
    monkeypatch.setattr(auth, "source", source)
    monkeypatch.setattr(auth, "non_repository_environment", lambda env, cwd: dict(env))
    monkeypatch.setattr(auth, "report", lambda values, **kwargs: report)
    monkeypatch.setattr(auth, "fallback", lambda report, **kwargs: overlay)
    monkeypatch.setattr(context, "mode", lambda: "on")
    monkeypatch.setattr(context, "describe", lambda report: None)
    monkeypatch.setattr(update_events, "auth_result", lambda item, **kwargs: results.append((item, kwargs)))
    monkeypatch.setattr(update_events, "auth_used", uses.append)
    environment, used = recovery._source_environment(selected, adopted.repo, {})
    assert environment["FIXTURE_AUTH_ROUTE"] == "manager"
    assert sources == [("manager-recovery", str(adopted.repo), {"purpose": "manager", "cwd": adopted.repo})]
    assert results[0][1] == {"applied": False, "available": True}
    assert not uses
    used()
    assert uses == [item.summary()]


@pytest.mark.parametrize("name,version", [
    ("foreign-package", "2.0.0"), ("copilot-extensions-worktree-manager", "0.0.1"),
])
def test_selected_target_contract_refuses_before_constructor(
    broken: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, version: str,
) -> None:
    calls: list[list[str]] = []

    def run(arguments: list[str], *, cwd: Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if "checkout" in arguments:
            payload = cwd / "worktree-manager"
            (payload / "scripts").mkdir(parents=True)
            (payload / "scripts" / "runtime_install.py").write_text("print('foreign')")
            (payload / "pyproject.toml").write_text(
                f'[project]\nname="{name}"\nversion="{version}"\n',
            )
        return subprocess.CompletedProcess(arguments, 0, "a" * 40 if "rev-parse" in arguments else "")

    monkeypatch.setattr(recovery, "_run", run)
    with pytest.raises(recovery.RecoveryRefused, match="package/version contract"):
        recovery.recover()
    assert not any("--describe-recovery" in arguments or "--recover-adopted" in arguments for arguments in calls)
    assert (broken.root / "current-version").read_text() == "0.6.35-dev1"
