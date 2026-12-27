"""Prepared update inputs retain the installed owner and exact source target."""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any, NoReturn, cast
import pytest
from agent_worktrees.update_gate import MACHINE_GATED_SKIP
from agent_worktrees import reconcile, update_events, update_runtime, update_runtime_plan
from agent_worktrees.update_runtime_source import PIN_ENV, PreparedRuntimeSource
from agent_worktrees.update_runtime_application import PreparedApplication

ROOT = Path(__file__).resolve().parents[3]
SelectedSource = tuple[Path, Path, Path, PreparedRuntimeSource]

@pytest.fixture
def selected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SelectedSource:
    owner, artifact, runtime = (tmp_path / name for name in ("owner", "artifact", "runtime"))
    owner.mkdir()
    scripts = owner / "scripts"
    scripts.mkdir()
    for path in (ROOT / "libs/versioned-runtime").glob("versioned_runtime*.py"):
        shutil.copyfile(path, scripts / path.name)
    (scripts / "command_binding.py").write_text("# owner lifecycle fixture\n")
    (owner / "plugin.json").write_text(json.dumps({
        "name": "agent-worktrees", "version": "1.0.0", "runtimeScope": "universal",
    }))
    shutil.copytree(owner, artifact)
    (artifact / "scripts/install.sh").write_text("exit 0\n")
    (artifact / "scripts/install.ps1").write_text("exit 0\n")
    (artifact / "scripts/install_source.py").write_text(
        'APPLICATION_INSTALL_CONTRACT = '
        '{"schema": "copilot-extensions.prepared-application-install", "version": 1}\n',
    )
    helper = ROOT / "libs/versioned-runtime/versioned_runtime_source.py"
    spec = importlib.util.spec_from_file_location("_update_source_fixture", helper)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    digest = module.assembly_hash(artifact)
    identity = module.SourceIdentity(
        "agent-worktrees", "1.0.0", "a" * 40, "b" * 40, digest,
        module.runtime_version("1.0.0", "a" * 40, digest),
    )
    (artifact / "runtime-source.json").write_text(json.dumps(identity.document()))
    application = tmp_path / "application"
    application.mkdir()
    (application / "application.json").write_text(json.dumps({
        "name": "agent-worktrees", "module": "agent_worktrees",
        "construction": {
            "identity": module.manifest_fields(identity),
            "runtime_version": identity.runtime_version + ".profile." + "e" * 16,
            "payload_hash": "9" * 64, "extras": [], "local_packages": ["agent-worktrees"],
        },
    }))
    (tmp_path / "install-source.json").write_text(json.dumps({
        "schema": "copilot-extensions.install-source", "version": 1, "kind": "source",
        "source_commit": identity.source_commit, "source_tree": identity.source_tree,
        "main_head": "f" * 40, "composition": {"main_seed": "f" * 40, "tree": "a" * 40},
        "projects": {"agent-worktrees": {
            "payload": "artifact", "source": identity.document(), "profile": "profile.json",
            "wheel_inputs": "wheels", "artifact": {}, "application": "application",
        }},
    }))
    prepared = PreparedApplication(tmp_path, "agent-worktrees", "null")
    source = PreparedRuntimeSource(artifact, json.dumps(module.manifest_fields(identity)), prepared)
    original = subprocess.run
    def run(argv: list[str], **kwargs: Any) -> Any:
        if "--native-inputs" in argv:
            return SimpleNamespace(returncode=0, stdout=prepared.selection, stderr="")
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "which", lambda name: sys.executable if name == "uv" else name)
    monkeypatch.setattr(
        reconcile, "runtime_installer_environment",
        lambda name, payload: (dict(os.environ), runtime),
    )
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: owner)
    monkeypatch.setattr(update_runtime, "_machine_gate_blocks", lambda *args: False)
    return owner, artifact, runtime, source


def plan(kind: str, owner: Path, source: PreparedRuntimeSource) -> update_runtime_plan.RuntimeUpdateStep:
    if kind == "engine":
        return update_runtime_plan.plan_engine(owner, "linux", force=False, source=source)
    if kind == "module":
        return update_runtime_plan.plan_module(
            "agent-worktrees", owner, "linux", force=False, source=source,
        )
    return update_runtime_plan.plan_registered(
        "agent-worktrees", "linux", force=False, source=source,
    )


@pytest.mark.parametrize("action", ["install", "repair"])
def test_native_engine_fresh_action_keeps_the_selected_artifact(selected: SelectedSource, action: str) -> None:
    owner, artifact, _, source = selected
    source = dataclasses.replace(source, application=None)
    step = update_runtime_plan.plan_engine(owner, "linux", force=True, source=source, action=action)
    assert not step.status
    assert step.argv[2] == action
    assert step.artifact == artifact
    assert step.environment[PIN_ENV] == source.identity


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
@pytest.mark.parametrize("custom_entry", [False, True])
def test_native_profile_flows_through_existing_plan_owner(
    selected: SelectedSource, kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, custom_entry: bool,
) -> None:
    owner, artifact, _, source = selected
    script = "native_source" if custom_entry else "install"
    if custom_entry:
        for extension in ("sh", "ps1"):
            (artifact / "scripts" / f"{script}.{extension}").write_text("exit 0\n")
    (artifact / "source-install.json").write_text(json.dumps({
        "schema": "copilot-extensions.native-source-install", "version": 1,
        "windows": {"script": f"scripts/{script}.ps1", "argument": "-InstallSource"},
        "posix": {"script": f"scripts/{script}.sh", "argument": "--install-source"},
    }))
    snapshot = tmp_path / "prepared"
    snapshot.mkdir()
    native = {
        "identity": json.loads(source.identity),
        "runtime_version": json.loads(source.identity)["runtime_version"] + ".profile." + "d" * 16,
        "payload_hash": "e" * 64,
    }
    source = dataclasses.replace(source, application=None, install_source=snapshot, native=json.dumps(native))
    monkeypatch.setattr(PreparedRuntimeSource, "validate", lambda *args: None)
    step = plan(kind, owner, source)
    assert not step.status
    assert step.target_version == native["runtime_version"]
    assert any(Path(argument) == artifact / "scripts" / f"{script}.sh" for argument in step.argv)
    index = step.argv.index("--install-source")
    assert step.argv[index + 1] == str(snapshot)
    assert step.environment[PIN_ENV] == source.identity
    assert step.fallback_argv == ()


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
def test_source_selection_does_not_skip_on_matching_package(selected: SelectedSource, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, artifact, runtime, source = selected
    monkeypatch.setattr(reconcile, "runtime_deployed_version", lambda *args, **kw: "1.0.0")
    step = plan(kind, owner, source)
    assert step.status == ""
    assert step.payload == owner
    assert step.artifact == artifact
    assert step.runtime_root == runtime
    assert step.target_version == cast(PreparedApplication, source.application).version
    assert step.environment[PIN_ENV] == source.identity
    assert step.environment["COPILOT_PLUGIN_STAGED_FROM"] == str(owner)
    assert "--install-application" in step.argv
    assert str(artifact / "scripts/install_source.py") in step.argv
    assert str(owner / "scripts/install.sh") not in step.argv


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
@pytest.mark.parametrize("content", [b"{", b'{"value":"\xff"}', b"[]",
                                   b'{"service":"agent-worktrees","service":"agent-worktrees"}'])
def test_unrecognized_source_receipt_plans_reconstruction_without_writes(selected: SelectedSource, kind: str, content: bytes) -> None:
    owner, _, runtime, source = selected
    runtime.mkdir()
    path = runtime / "deploy-manifest.json"
    path.write_bytes(content)
    step = plan(kind, owner, source)
    assert not step.blocked and step.status == ""
    assert path.read_bytes() == content
    assert list(runtime.iterdir()) == [path]


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
@pytest.mark.parametrize("fault", ["storage", "foreign-service", "directory"])
def test_legacy_receipt_cannot_veto_application_reconstruction(selected: SelectedSource, kind: str, fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, _, runtime, source = selected
    runtime.mkdir()
    path = runtime / "deploy-manifest.json"
    if fault == "directory":
        path.mkdir()
    else:
        path.write_text('{"service":"another-plugin"}' if fault == "foreign-service" else "{")
    if fault == "storage":
        original = Path.read_text

        def unreadable(target: Path, *args: Any, **kwargs: Any) -> str:
            if target == path:
                raise PermissionError("fixture storage failure")
            return original(target, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
    assert not plan(kind, owner, source).blocked


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
@pytest.mark.parametrize("change", [
    "none", "commit", "tree", "selector", "version", "slot", "venv", "completion", "service",
    "interpreter",
])
def test_only_complete_selected_source_receipt_skips(selected: SelectedSource, kind: str, change: str) -> None:
    owner, artifact, runtime, source = selected
    runtime.mkdir()
    version = cast(PreparedApplication, source.application).version
    slot = runtime / "versions" / version
    slot.mkdir(parents=True)
    python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    if change != "interpreter":
        python.touch()
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": os.getpid(),
        "payload_hash": "9" * 64,
    }))
    declaration = json.loads(cast(PreparedApplication, source.application).declaration)
    identity = json.loads(source.identity)["runtime_source"]
    receipt = {"state": "installed", "version": version}
    if change in {"commit", "tree"}:
        identity[f"source_{change}"] = "c" * 40
    if change == "version":
        receipt["version"] = "another-slot"
    if change == "venv":
        python.unlink()
    if change == "completion":
        (slot / ".install-complete.json").write_text("{}")
    if change == "service":
        declaration["name"] = "another-runtime"
    (slot / "install-success.json").write_text(json.dumps(receipt))
    (slot / "application.json").write_text(json.dumps(declaration))
    (slot / "runtime-source.json").write_text(json.dumps(identity))
    if change == "slot":
        slot.rename(slot.with_name("unselected"))
    (runtime / "current-version").write_text(
        "another-slot" if change == "selector" else version,
    )
    (runtime / "last-known-good").write_text(version)
    step = plan(kind, owner, source)
    assert step.status == ("SKIPPED (current)" if change == "none" else "")


def test_old_prepared_helper_refuses_instead_of_ignoring_pin(selected: SelectedSource) -> None:
    owner, artifact, runtime, source = selected
    helper = artifact / "scripts/versioned_runtime_source.py"
    helper.write_text("print('{}')\n")
    step = plan("engine", owner, source)
    assert step.blocked
    assert "does not support transaction source pinning" in step.status
    assert not runtime.exists()


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
@pytest.mark.parametrize("fault", ["", "source", "completion", "selector"])
def test_selected_repair_generation_preserves_exact_source_currentness(selected: SelectedSource, kind: str, fault: str) -> None:
    owner, artifact, runtime, source = selected
    version = cast(PreparedApplication, source.application).version + ".repair." + "d" * 32
    slot = runtime / "versions" / version
    slot.mkdir(parents=True)
    python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()
    (slot / ".install-complete.json").write_text(json.dumps(
        {} if fault == "completion" else {
            "version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": os.getpid(),
            "payload_hash": "9" * 64,
        },
    ))
    identity = json.loads(source.identity)["runtime_source"]
    if fault == "source":
        identity["source_commit"] = "b" * 40
    (slot / "runtime-source.json").write_text(json.dumps(identity))
    (slot / "application.json").write_text(cast(PreparedApplication, source.application).declaration)
    (slot / "install-success.json").write_text(json.dumps({"state": "installed", "version": version}))
    (runtime / "current-version").write_text("foreign" if fault == "selector" else version)
    (runtime / "last-known-good").write_text(version)
    assert plan(kind, owner, source).status == ("" if fault else "SKIPPED (current)")


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
def test_prepared_source_cannot_weaken_its_own_machine_gate(selected: SelectedSource, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, artifact, runtime, source = selected
    monkeypatch.setattr(reconcile, "manifest_runtime_scope", lambda path: (
        "machine-gated" if path == artifact else "universal"
    ))
    monkeypatch.setattr(
        update_runtime, "_machine_gate_blocks", lambda name, scope, project: scope == "machine-gated",
    )
    step = plan(kind, owner, source)
    assert step.status == MACHINE_GATED_SKIP
    assert not step.eligible and not runtime.exists()


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
def test_source_input_mutation_blocks_planning(selected: SelectedSource, kind: str) -> None:
    owner, artifact, runtime, source = selected
    (artifact / "changed.py").write_text("CHANGED = True\n")
    step = plan(kind, owner, source)
    assert step.blocked and "payload bytes" in step.status
    assert not runtime.exists()


def test_source_execution_revalidates_without_legacy_install_retry(selected: SelectedSource, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, artifact, runtime, source = selected
    step = plan("module", owner, source)
    assert not step.fallback_argv
    step = dataclasses.replace(step, fallback_argv=step.argv)
    captured = []
    references = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.append((argv, kwargs))
        return SimpleNamespace(
            status="installer exited 1",
            diagnostics={"attempt": f"{len(captured):032x}", "status": "available"},
        )

    monkeypatch.setattr(update_runtime, "_run_human_installer", run)
    monkeypatch.setattr(
        update_events, "installer_diagnostics",
        lambda component, reference, *, phase: references.append((component, reference)),
    )
    assert update_runtime._execute_runtime_step(step) == "installer exited 1"
    assert len(captured) == 1
    for argv, kwargs in captured:
        assert argv[3] == str(owner / "scripts/command_binding.py")
        assert "--managed-deployment" in argv
        assert "--deferred-runtime" in argv
        assert argv[argv.index("--source-payload-root") + 1] == str(owner)
        assert kwargs["cwd"] == artifact
        assert kwargs["env"][PIN_ENV] == source.identity
        assert kwargs["target_version"] == cast(PreparedApplication, source.application).version
        assert kwargs["diagnostics"] is True
        assert kwargs["receipt"]() is None
    assert "--install-application" in captured[0][0]
    assert references == [
        ("agent-worktrees@copilot-extensions", {"attempt": f"{index:032x}", "status": "available"})
        for index in (1,)
    ]


def test_source_execution_refuses_changed_inputs_before_launch(selected: SelectedSource, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, artifact, runtime, source = selected
    step = plan("engine", owner, source)
    (artifact / "changed.py").write_text("CHANGED = True\n")
    monkeypatch.setattr(
        update_runtime, "_run_human_installer", lambda *a, **kw: pytest.fail("must not launch"),
    )
    assert "payload bytes" in update_runtime._execute_runtime_step(step)
    assert not runtime.exists()


@pytest.mark.parametrize("failure", ["rejected", "os-error", "value-error"])
def test_source_footprint_refusal_retains_installer_diagnostic_event(
    selected: SelectedSource, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    owner, _, _, source = selected
    source = dataclasses.replace(source, application=None)
    step = plan("engine", owner, source)
    assert not step.status
    reference = {"attempt": "c" * 32, "status": "available"}
    references: list[tuple[str, dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert kwargs["diagnostics"] is True
        return SimpleNamespace(status="OK", diagnostics=reference)

    def footprint(_step: update_runtime_plan.RuntimeUpdateStep) -> bool:
        assert references == [("agent-worktrees@copilot-extensions", reference)]
        if failure != "rejected":
            raise (OSError if failure == "os-error" else ValueError)("footprint probe failed")
        return False

    monkeypatch.setattr(update_runtime, "_run_human_installer", run)
    monkeypatch.setattr(
        update_events, "installer_diagnostics",
        lambda component, diagnostics, *, phase: references.append((component, diagnostics)),
    )
    monkeypatch.setattr(update_runtime_plan, "_runtime_footprint_current", footprint)
    assert update_runtime._execute_runtime_step(step).startswith("source deployment receipt invalid:")
    assert references == [("agent-worktrees@copilot-extensions", reference)]


@pytest.mark.parametrize("change", ["declaration", "composition"])
def test_complete_application_handoff_rejects_changed_prepared_inputs(selected: SelectedSource, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    owner, artifact, runtime, source = selected
    step = plan("engine", owner, source)
    if change == "declaration":
        path = cast(PreparedApplication, source.application).snapshot / "application" / "application.json"
        document = json.loads(path.read_text())
        document["module"] = "another_application"
    else:
        path = cast(PreparedApplication, source.application).snapshot / "install-source.json"
        document = json.loads(path.read_text())
        document["composition"]["tree"] = "c" * 40
    path.write_text(json.dumps(document))
    monkeypatch.setattr(
        update_runtime, "_run_human_installer", lambda *a, **kw: pytest.fail("must not launch"),
    )
    assert "inputs changed after selection" in update_runtime._execute_runtime_step(step)
    assert not runtime.exists()


@pytest.mark.parametrize("kind", ["engine", "module", "registered"])
def test_forced_source_install_selects_canonical_repair_without_legacy_retry(selected: SelectedSource, kind: str) -> None:
    owner, artifact, runtime, source = selected
    if kind == "engine":
        step = update_runtime_plan.plan_engine(owner, "linux", force=True, source=source)
    elif kind == "module":
        step = update_runtime_plan.plan_module(
            "agent-worktrees", owner, "linux", force=True, source=source,
        )
    else:
        step = update_runtime_plan.plan_registered(
            "agent-worktrees", "linux", force=True, source=source,
        )
    assert not step.blocked, step.status
    assert "--repair" in step.argv and "--install-application" in step.argv
    assert not step.fallback_argv
    assert not runtime.exists()


def test_raw_source_identity_keeps_the_legacy_target_separate_from_application_authority(selected: SelectedSource) -> None:
    owner, artifact, runtime, source = selected
    step = plan("engine", owner, dataclasses.replace(source, application=None))
    assert not step.blocked and cast(PreparedRuntimeSource, step.source).application is None
    assert step.artifact == artifact
    assert step.target_version == json.loads(source.identity)["runtime_version"]
    assert "--install-application" not in step.argv
    assert step.fallback_argv == ()
    assert not runtime.exists()


@pytest.mark.parametrize(("status", "exit_code"), [
    ("OK", 0), ("installer exited 75", 75), ("installer exited 76", 76),
    ("timed out (deadline hit during build)", 1),
])
def test_source_step_retains_engine_outcome_recording(selected: SelectedSource, monkeypatch: pytest.MonkeyPatch, status: str, exit_code: int) -> None:
    owner, artifact, runtime, source = selected
    step = plan("engine", owner, source)
    calls: list[Any] = []
    def execute(selected: update_runtime_plan.RuntimeUpdateStep) -> str:
        calls.append(selected)
        return status
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", execute)
    monkeypatch.setattr(update_events, "record", lambda *a, **kw: calls.append(a))
    assert update_runtime._run_engine_installer(
        list(step.argv), owner, step.deadline_s, step.environment,
        runtime_root=runtime, target_version=source.version, source_step=step,
    ) == exit_code
    assert calls[0] is step and calls[1][0] == "engine_runtime"


def test_ordinary_runtime_environment_drops_inherited_source_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PIN_ENV, "foreign selection")
    assert PIN_ENV not in reconcile.clean_runtime_installer_environment()


def test_malformed_selected_source_is_not_an_untyped_key_error(selected: SelectedSource) -> None:
    *_, source = selected
    for invalid in ({}, {"runtime_source": {}, "runtime_version": "version"}):
        with pytest.raises(ValueError, match="complete source selection"):
            dataclasses.replace(source, identity=json.dumps(invalid))


@pytest.mark.parametrize("kind", ["engine", "module", "registered", "execute"])
def test_completion_probe_timeout_is_an_attributable_failed_step(selected: SelectedSource, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    owner, artifact, runtime, source = selected
    runtime.mkdir()
    version = cast(PreparedApplication, source.application).version
    slot = runtime / "versions" / version
    slot.mkdir(parents=True)
    python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()
    (slot / "runtime-source.json").write_text(json.dumps(json.loads(source.identity)["runtime_source"]))
    (slot / "application.json").write_text(cast(PreparedApplication, source.application).declaration)
    (slot / "install-success.json").write_text(json.dumps({"state": "installed", "version": version}))
    (runtime / "current-version").write_text(version)
    (runtime / "last-known-good").write_text(version)
    original = subprocess.run
    seen_probe_timeouts: list[object] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        if "is-complete" in argv:
            seen_probe_timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 30))
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    if kind == "execute":
        step = update_runtime_plan.RuntimeUpdateStep(
            "agent-worktrees", "engine_runtime", owner, source=source,
            runtime_root=runtime, project_root=ROOT, target_version=source.version,
            environment={**os.environ, PIN_ENV: source.identity},
            argv=(sys.executable, "-c", "raise AssertionError('must not run')"),
        )

        def installer(argv: list[str], **kwargs: Any) -> NoReturn:
            kwargs["receipt"]()
            pytest.fail("timed-out receipt must refuse execution")

        monkeypatch.setattr(update_runtime, "_run_human_installer", installer)
        status = update_runtime._execute_runtime_step(step)
    else:
        step = plan(kind, owner, source)
        assert step.blocked
        status = step.status
    assert "Application completion probe failed" in status
    assert seen_probe_timeouts == [120 if os.name == "nt" else 30]


def test_source_validation_uses_windows_defender_budget_and_reports_timeout_cleanly(
    selected: SelectedSource, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import update_runtime_source as urs

    owner, _artifact, _runtime, source = selected
    seen_timeouts: list[object] = []
    original = subprocess.run

    def capture_run(argv: list[str], **kwargs: Any) -> Any:
        if any("versioned_runtime_source.py" in str(arg) for arg in argv):
            seen_timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 0))
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", capture_run)
    with pytest.raises(ValueError, match="Prepared source validation timed out"):
        source.validate("agent-worktrees", owner, dict(os.environ))
    assert seen_timeouts == [urs.SOURCE_VALIDATION_TIMEOUT_S]
    assert urs.SOURCE_VALIDATION_TIMEOUT_S == (180 if os.name == "nt" else 60)

