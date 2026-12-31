"""One-plugin update admission, exact effects and read-only observed inventory."""

import argparse
from collections.abc import Callable, Iterator
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import venv
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar

import pytest

from agent_worktrees import installation_updates as owner
from agent_worktrees import config, reconcile, update_cli, update_options, update_runtime, update_runtime_plan
from agent_worktrees.update_runtime_source import PreparedRuntimeSource

PLAN_REGISTERED = update_runtime_plan.plan_registered
DEPLOYED_VERSION = reconcile.runtime_deployed_version
_T = TypeVar("_T")
_R = TypeVar("_R")


def _record(calls: list[_T], value: _T, result: _R) -> _R:
    calls.append(value)
    return result


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    payloads = {}
    for name, scope in (("agent-example", "universal"), ("guide", "none"), ("agent-other", "universal")):
        path = tmp_path / name
        path.mkdir()
        (path / "plugin.json").write_text(json.dumps({"name": name, "version": "2", "runtimeScope": scope}))
        payloads[name] = path
    target = update_runtime._RegisteredPluginTarget(tmp_path, update_runtime._PluginActivation.ACTIVE)
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {name: target for name in payloads})
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", payloads.get)
    monkeypatch.setattr(reconcile, "discover_core_payload_dirs", lambda: list(payloads.items()))
    monkeypatch.setattr(reconcile, "resolve_runtime_installation", lambda name, path: SimpleNamespace(
        runtime_root=tmp_path / "selected" / name, actual_mode="legacy", reason="fixture",
    ))
    monkeypatch.setattr(reconcile, "runtime_deployed_version", lambda *a, **k: "1")
    monkeypatch.setattr(reconcile, "runtime_running_version", lambda *a, **k: "0")
    monkeypatch.setattr(config, "detect_platform", lambda: "linux")
    monkeypatch.setattr(update_runtime, "_refresh_marketplace", lambda *a, **k: True)
    monkeypatch.setattr(update_runtime_plan, "plan_registered", lambda name, *a, **k:
        update_runtime_plan.RuntimeUpdateStep(name, "runtime_reconcile", payloads[name], eligible=True))
    return payloads


def test_inventory_is_read_only_and_does_not_confuse_versions(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: pytest.fail("browse acquired a payload"))
    before = {p: p.read_bytes() for root in installed.values() for p in root.rglob("*") if p.is_file()}
    facts = owner.inventory()
    assert facts["runtime_sources"] == {
        "schema": "copilot-extensions.prepared-runtime-sources", "version": 2,
        "prepared_install_source": 1,
        "application_footprint_targeting": 1,
        "target_contract": {"schema": "copilot-extensions.runtime-source-target", "version": 1},
        "application_profiles": {},
    }
    rows = {row["id"]: row for row in facts["entries"]}
    assert rows["agent-example"]["payload"] == "2"
    assert rows["agent-example"]["selected"] == "1"
    assert rows["agent-example"]["running"] == "0"
    assert rows["guide"]["selected"] == "not applicable"
    assert rows["guide"]["updatable"]
    assert not rows["agent-worktrees"]["installed"]
    assert before == {p: p.read_bytes() for p in before}


def installed_capability_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from agent_worktrees import project_update_controller

    root = tmp_path / "engine"
    prefix = root / "versions" / "1.0"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(
        project_update_controller, "__file__", str(prefix / "site" / "agent_worktrees" / "project_update_controller.py"),
    )
    monkeypatch.setattr(config, "install_dir", lambda: root)
    return prefix


@pytest.mark.parametrize("capable", [False, True])
def test_inventory_advertises_delegation_only_with_a_capable_driver(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capable: bool,
) -> None:
    from agent_worktrees import update_driver_cli

    prefix = installed_capability_runtime(tmp_path, monkeypatch)
    for module in (update_options, update_driver_cli):
        monkeypatch.setattr(module, "__file__", str(prefix / "site" / f"{module.__name__}.py"))
    driver = SimpleNamespace(
        __file__=str(prefix / "site" / "update_driver" / "__init__.py"),
        UPDATE_AUTHORITY_CAPABILITY="suite-update-authority/v1" if capable else None,
        current_authority=lambda **_kwargs: None,
        borrowed_custody=lambda: None,
        participant_environment=lambda: {},
        status=lambda *_args, **_kwargs: None,
        runtime_command=lambda *_args, **_kwargs: None,
    )
    monkeypatch.setitem(sys.modules, "update_driver", driver)
    capability = owner.inventory()["project_controller_delegation"]
    assert capability == ({
        "schema": "copilot-extensions.project-update-delegation",
        "version": 1, "engine_fallback": True, "isolated_runtime_phase": True,
        "targeted_payload_install": False, "project_integration": False,
        "runtime_backend_intent": True,
    } if capable else None)


@pytest.mark.parametrize("foreign", ["options", "driver"])
def test_runtime_backend_intent_capability_requires_selected_modules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, foreign: str,
) -> None:
    from agent_worktrees import project_update_controller, update_driver_cli

    prefix = tmp_path / "selected"
    for name, module in (("options", update_options), ("driver", update_driver_cli)):
        root = tmp_path / "foreign" if name == foreign else prefix
        monkeypatch.setattr(module, "__file__", str(root / f"{name}.py"))
    assert not project_update_controller._runtime_backend_intent_capability(prefix)


@pytest.mark.parametrize("foreign", [False, True])
def test_project_integration_capability_requires_selected_runtime(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, foreign: bool,
) -> None:
    from agent_worktrees import manager_launch_cli, manager_recovery, picker_profiles_cli, update_integration

    prefix = installed_capability_runtime(tmp_path, monkeypatch)
    for module in (update_cli, update_integration, manager_launch_cli, manager_recovery, picker_profiles_cli):
        root = tmp_path / "foreign" if foreign and module is update_integration else prefix / "site"
        monkeypatch.setattr(
            module, "__file__", str(root / "agent_worktrees" / f"{module.__name__.split('.')[-1]}.py"),
        )
    driver = SimpleNamespace(
        __file__=str(prefix / "site" / "update_driver" / "__init__.py"),
        UPDATE_AUTHORITY_CAPABILITY="suite-update-authority/v1",
        current_authority=lambda **_kwargs: None, borrowed_custody=lambda: None,
        participant_environment=lambda: {}, status=lambda *_a, **_k: None,
        runtime_command=lambda *_a, **_k: None,
    )
    monkeypatch.setitem(sys.modules, "update_driver", driver)
    capability = owner.inventory()["project_controller_delegation"]
    assert capability["project_integration"] is not foreign


@pytest.mark.parametrize("missing", ["foreign-profile", "profile-binding", "controller-selection"])
def test_project_integration_requires_verified_profile_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: str,
) -> None:
    from agent_worktrees import (
        manager_launch_cli, manager_recovery, picker_profiles_cli,
        project_update_controller, update_integration,
    )

    prefix = installed_capability_runtime(tmp_path, monkeypatch)
    for module in (update_cli, update_integration, manager_launch_cli, manager_recovery, picker_profiles_cli):
        root = tmp_path / "foreign" if missing == "foreign-profile" and module is picker_profiles_cli else prefix
        monkeypatch.setattr(module, "__file__", str(root / "site" / f"{module.__name__.split('.')[-1]}.py"))
    if missing == "profile-binding":
        monkeypatch.setattr(picker_profiles_cli, "CONTROLLER_PROFILE_REFRESH_CAPABILITY", None, raising=False)
    elif missing == "controller-selection":
        monkeypatch.setattr(manager_recovery, "controller_selection", None)
    assert not project_update_controller._project_integration_capability(prefix)


@pytest.mark.parametrize("foreign", [False, True])
def test_targeted_payload_install_requires_local_activation_owner(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, foreign: bool,
) -> None:
    from agent_worktrees import update_acquisition, update_driver_cli

    prefix = installed_capability_runtime(tmp_path, monkeypatch)
    for module in (update_acquisition, update_cli, update_driver_cli, update_options, update_runtime):
        monkeypatch.setattr(
            module, "__file__", str(prefix / "site" / "agent_worktrees" / f"{module.__name__.split('.')[-1]}.py"),
        )
    driver = SimpleNamespace(
        __file__=str(prefix / "site" / "update_driver" / "__init__.py"),
        UPDATE_AUTHORITY_CAPABILITY="suite-update-authority/v1",
        current_authority=lambda **_kwargs: None, borrowed_custody=lambda: None,
        participant_environment=lambda: {}, status=lambda *_a, **_k: None,
        runtime_command=lambda *_a, **_k: None,
    )
    activation = SimpleNamespace(
        __file__=str((tmp_path / "foreign" if foreign else prefix / "site") / "plugin_activation" / "__init__.py"),
        activation_custody=lambda *_a, **_k: None,
        ActivationCustody=SimpleNamespace(preserve=lambda *_a, **_k: None),
        ActivationPreservation=SimpleNamespace(
            confirm_quiescent=lambda *_a: None, confirm_posix_quiescent=lambda *_a: None,
            confirm_not_launched=lambda *_a: None,
        ),
    )
    monkeypatch.setitem(sys.modules, "update_driver", driver)
    monkeypatch.setitem(sys.modules, "plugin_activation", activation)
    capability = owner.inventory()["project_controller_delegation"]
    assert capability["targeted_payload_install"] is (not foreign)


def test_inventory_does_not_advertise_an_incomplete_driver(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    prefix = installed_capability_runtime(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "update_driver", SimpleNamespace(
        __file__=str(prefix / "site" / "update_driver" / "__init__.py"),
        UPDATE_AUTHORITY_CAPABILITY="suite-update-authority/v1",
    ))
    assert owner.inventory()["project_controller_delegation"] is None


@pytest.mark.parametrize("foreign", ["controller", "driver", "installation"])
def test_inventory_does_not_advertise_foreign_runtime_code(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, foreign: str,
) -> None:
    from agent_worktrees import project_update_controller

    prefix = installed_capability_runtime(tmp_path, monkeypatch)
    driver = SimpleNamespace(
        __file__=str(prefix / "site" / "update_driver" / "__init__.py"),
        UPDATE_AUTHORITY_CAPABILITY="suite-update-authority/v1",
        current_authority=lambda **_kwargs: None, borrowed_custody=lambda: None,
        participant_environment=lambda: {}, status=lambda *_a, **_k: None,
        runtime_command=lambda *_a, **_k: None,
    )
    monkeypatch.setitem(sys.modules, "update_driver", driver)
    if foreign == "controller":
        monkeypatch.setattr(project_update_controller, "__file__", str(tmp_path / "checkout" / "controller.py"))
    elif foreign == "driver":
        driver.__file__ = str(tmp_path / "checkout" / "driver.py")
    else:
        monkeypatch.setattr(config, "install_dir", lambda: tmp_path / "other-engine")
    assert owner.inventory()["project_controller_delegation"] is None


@pytest.mark.parametrize("valid", [False, True])
def test_inventory_observes_application_selection_not_stale_legacy_version(
    installed: dict[str, Path], tmp_path: Path, valid: bool,
) -> None:
    root = tmp_path / "selected" / "agent-example"
    version = "2.0.0+source.fixture.profile.fixture"
    slot = root / "versions" / version
    slot.mkdir(parents=True)
    (root / "current-version").write_text(version)
    (slot / "application.json").write_text(json.dumps({
        "name": "agent-example" if valid else "another-component",
    }))
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    row = next(row for row in owner.inventory()["entries"] if row["id"] == "agent-example")
    assert row["selected"] == (version if valid else "unknown / invalid application selection")
    assert row["updatable"] and row["running"] == "0"
    assert before == {path: path.read_bytes() for path in before}


@pytest.mark.parametrize("selected", ["dev", "dev-" + "a" * 32, "dev-" + "b" * 64, "dev-../outside"])
def test_inventory_keeps_legacy_dev_manifest_fallback_without_accepting_unsafe_names(
    installed: dict[str, Path], tmp_path: Path, selected: str,
) -> None:
    root = tmp_path / "selected" / "agent-example"
    root.mkdir(parents=True)
    marker = root / "current-version"
    marker.write_text(selected, encoding="utf-8")
    before = marker.read_bytes(), marker.stat().st_mtime_ns
    row = next(row for row in owner.inventory()["entries"] if row["id"] == "agent-example")
    assert row["selected"] == ("unknown / invalid application selection" if ".." in selected else "1")
    assert row["running"] == "0" and row["updatable"]
    assert (marker.read_bytes(), marker.stat().st_mtime_ns) == before


@pytest.mark.parametrize("available", [False, True])
def test_inventory_source_profile_support_does_not_change_marketplace_eligibility(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, available: bool,
) -> None:
    from agent_worktrees import update_runtime_target as target

    payload = tmp_path / "agent-containers"
    payload.mkdir()
    (payload / "plugin.json").write_text(json.dumps({
        "name": "agent-containers", "version": "2", "runtimeScope": "universal",
    }))
    installed["agent-containers"] = payload
    root = tmp_path / "selected" / "agent-containers"
    selection = {"fixture": "owned-profile"}
    calls = []
    monkeypatch.setattr(reconcile, "runtime_installer_environment", lambda *a: ({"PROFILE_ENV": "selected"}, root))

    def profile(
        name: str, owner: Path, runtime: Path, environment: dict[str, str],
    ) -> dict[str, str]:
        calls.append(name)
        assert (name, owner, runtime, environment) == (
            "agent-containers", payload, root, {"PROFILE_ENV": "selected"},
        )
        if not available:
            raise ValueError("update installed profile tooling")
        return selection

    monkeypatch.setattr(target, "application_profile", profile)
    result = owner.inventory()
    row = next(row for row in result["entries"] if row["id"] == "agent-containers")
    assert row["updatable"] and row["limitation"] == ""
    expected: dict[str, object] = (
        {"selection": selection} if available else {"error": "update installed profile tooling"}
    )
    assert result["runtime_sources"]["application_profiles"] == {"agent-containers": expected}
    assert calls == ["agent-containers"]
    assert not root.exists()


def test_inventory_does_not_spawn_current_footprint_probes(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    engine = tmp_path / "agent-worktrees"
    (engine / "scripts").mkdir(parents=True)
    (engine / "plugin.json").write_text('{"name":"agent-worktrees","version":"2","runtimeScope":"universal"}')
    (engine / "modules.json").write_text('{"modules":[{"name":"agent-other"}]}')
    for extension in ("sh", "ps1"):
        (engine / "scripts" / f"install.{extension}").write_text("AGENT_WORKTREES_TARGETED_UPDATE")
    installed["agent-worktrees"] = engine
    monkeypatch.setattr(update_runtime_plan, "plan_registered", PLAN_REGISTERED)
    monkeypatch.setattr(reconcile, "runtime_deployed_version", lambda *a, **k: "2")
    monkeypatch.setattr(reconcile, "hook_shims_drifted", lambda *a: False)
    monkeypatch.setattr(reconcile, "runtime_installer_environment", lambda *a: ({}, tmp_path / "runtime"))
    monkeypatch.setattr(update_runtime, "_machine_gate_blocks", lambda *a: False)
    monkeypatch.setattr(update_runtime, "_invocation_update_context", lambda: tmp_path)
    monkeypatch.setattr(update_runtime_plan, "_runtime_footprint_current",
                        lambda *a: pytest.fail("inventory probed runtime readiness"))
    rows = {row["id"]: row for row in owner.inventory()["entries"]}
    assert all(rows[name]["updatable"] for name in (
        "agent-worktrees", "agent-example", "agent-other",
    ))


@pytest.mark.parametrize("name", ["guide", "agent-example"])
def test_target_acquires_and_executes_only_selected_owner(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda target, market, **k: _record(calls, ("payload", target), "OK"))
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", lambda step: _record(calls, ("runtime", step.name), "OK"))
    monkeypatch.setattr(update_runtime, "_fast_forward_project_anchors", lambda: pytest.fail("target updated anchors"))
    monkeypatch.setattr(update_cli, "_prune_stale_pivots_after_update", lambda: pytest.fail("target pruned unrelated pivots"))
    before = (installed["agent-other"] / "plugin.json").read_bytes()
    assert update_cli._update_in_plugin_steps(argparse.Namespace(target=name)) == 0
    assert calls == [("payload", name), ("runtime", name)]
    assert (installed["agent-other"] / "plugin.json").read_bytes() == before


def test_failed_acquisition_stops_runtime_and_retry_reuses_target(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    results = iter(["authentication denied", "OK"])
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda target, market, **k: next(results))
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", lambda step: _record(calls, step.name, "OK"))
    assert owner.update_target("agent-example") == 1
    assert calls == []
    assert owner.update_target("agent-example") == 0
    assert calls == ["agent-example"]


def test_policy_block_is_visible_and_refuses_before_acquisition(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_runtime_plan, "plan_registered", lambda name, *a, **k:
        update_runtime_plan.RuntimeUpdateStep(name, "runtime_reconcile", installed[name], status="SKIPPED (machine policy)"))
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: pytest.fail("blocked policy acquired"))
    rows = {row["id"]: row for row in owner.inventory()["entries"]}
    assert not rows["agent-example"]["updatable"]
    assert "machine policy" in rows["agent-example"]["limitation"]
    assert owner.update_target("agent-example") == 1


@pytest.mark.parametrize("name", ["unknown", "../other", "agent-example/other"])
def test_unknown_or_unsafe_target_never_becomes_suite_update(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: pytest.fail("invalid target acquired"))
    assert owner.update_target(name) == 1


def test_old_engine_installer_cannot_recover_manager_as_target_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "plugin.json").write_text('{"runtimeScope":"universal"}')
    for ext in ("sh", "ps1"):
        (tmp_path / "scripts" / f"install.{ext}").write_text("old installer")
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: tmp_path)
    monkeypatch.setattr(update_runtime_plan, "plan_engine", lambda *a, **k:
        update_runtime_plan.RuntimeUpdateStep("agent-worktrees", "engine_runtime", tmp_path))
    selected = update_runtime._RegisteredPluginTarget(None, update_runtime._PluginActivation.ACTIVE)
    with pytest.raises(ValueError, match="lacks targeted"):
        owner.target_plan("agent-worktrees", selected)
    for ext in ("sh", "ps1"):
        (tmp_path / "scripts" / f"install.{ext}").write_text("AGENT_WORKTREES_TARGETED_UPDATE")
    assert owner.target_plan("agent-worktrees", selected).environment["AGENT_WORKTREES_TARGETED_UPDATE"] == "1"


@pytest.mark.parametrize("prepared_supported", [False, True])
@pytest.mark.parametrize("declared", [False, True])
def test_isolated_engine_checks_execution_artifact_not_authority(
    tmp_path: Path, prepared_supported: bool, declared: bool,
) -> None:
    authority, prepared = tmp_path / "authority", tmp_path / "prepared"
    for payload, supported in ((authority, not prepared_supported), (prepared, prepared_supported)):
        (payload / "scripts").mkdir(parents=True)
        for extension in ("sh", "ps1"):
            (payload / "scripts" / f"{'construct' if declared else 'install'}.{extension}").write_text(
                "AGENT_WORKTREES_TARGETED_UPDATE" if supported else "old installer",
            )
        if declared:
            (payload / "source-install.json").write_text(json.dumps({
                "schema": "copilot-extensions.native-source-install", "version": 1,
                "windows": {"script": "scripts/construct.ps1", "argument": "-FromBundle"},
                "posix": {"script": "scripts/construct.sh", "argument": "--from-bundle"},
            }))
    identity = {
        "runtime_source": {"plugin": "agent-worktrees", "package_version": "1"},
        "runtime_version": "1",
    }
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    step = update_runtime_plan.RuntimeUpdateStep(
        "agent-worktrees", "engine_runtime", authority,
        source=PreparedRuntimeSource(
            prepared, json.dumps(identity), install_source=inputs if declared else None,
            native=json.dumps({
                "identity": identity, "runtime_version": "1.profile.fixture", "payload_hash": "a" * 64,
            }) if declared else None,
        ),
    )
    if prepared_supported:
        assert owner.isolated_engine_step(step).environment["AGENT_WORKTREES_TARGETED_UPDATE"] == "1"
    else:
        with pytest.raises(ValueError, match="lacks targeted"):
            owner.isolated_engine_step(step)


@pytest.mark.skipif(os.name == "nt", reason="native POSIX installer function")
@pytest.mark.parametrize("targeted", [False, True])
def test_posix_engine_installer_recovery_matches_selected_scope(tmp_path: Path, targeted: bool) -> None:
    from agent_procutil import no_window_kwargs

    payload = Path(__file__).resolve().parents[1]
    text = (payload / "scripts" / "install.sh").read_text()
    function = "_deploy_python_runtime() {" + text.split(
        "_deploy_python_runtime() {", 1,
    )[1].split("\n}\n", 1)[0] + "\n}\n"
    (tmp_path / "runtime_install.py").write_text(
        "import json, os, pathlib, sys\n"
        "assert ('--recover-adopted-manager' in sys.argv) == "
        "(os.environ.get('AGENT_WORKTREES_TARGETED_UPDATE') != '1')\n"
        "pathlib.Path(sys.argv[sys.argv.index('--result') + 1]).write_text(json.dumps({"
        "'runtime_version': 'fixture', 'runtime_python': sys.executable, "
        "'deployment_manifest_published': True, 'helpers_published': True}))\n",
    )
    script = function + r"""
set -eu
ACTION=update
OWNER_ARG=
INSTALL_SOURCE_ARG=
CONTEXTUAL_INSTALL=false
PLUGIN_DIR="$FIXTURE_ROOT"
SCRIPT_DIR="$FIXTURE_ROOT"
INSTALL_DIR="$FIXTURE_ROOT/root"
VENV_DIR="$INSTALL_DIR/versions/fixture"
_bootstrap_python() { printf '%s\n' "$FIXTURE_PYTHON"; }
_ensure_uv() { :; }
_ensure_uv_index() { :; }
_assert_source_runtime() { :; }
ok() { :; }
err() { printf '%s\n' "$*" >&2; }
_deploy_python_runtime
[[ "$PYTHON_RUNTIME_MANIFEST_PUBLISHED" == 1 ]]
"""
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=20,
        env={
            **os.environ, "FIXTURE_ROOT": str(tmp_path), "FIXTURE_PYTHON": sys.executable,
            "AGENT_WORKTREES_TARGETED_UPDATE": "1" if targeted else "",
        },
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_installer_branches_preserve_unrelated_finishing_effects() -> None:
    root = Path(__file__).resolve().parents[1] / "scripts"
    for ext, start, finish in (
        ("sh", 'if [[ "${AGENT_WORKTREES_TARGETED_UPDATE', "\n        fi"),
        ("ps1", "if ($env:AGENT_WORKTREES_TARGETED_UPDATE", "\n        }"),
    ):
        text = (root / f"install.{ext}").read_text()
        assert "TARGETED_UPDATE" in text
        assert "--recover-adopted-manager" in text
        branch = text[text.index(start):]
        branch = branch[:branch.index(finish)]
        assert "exit 0" in branch
        assert "reconcile_binstubs" not in branch and "Reconcile-Binstubs" not in branch


def test_target_flags_survive_driver_forwarding_and_reject_force() -> None:
    args = argparse.Namespace(target="guide")
    assert update_options.forwarded_flags(args) == ["--target", "guide"]
    with pytest.raises(SystemExit):
        update_options.validate_auth_flags(argparse.Namespace(target="guide", force=True))
    with pytest.raises(SystemExit):
        update_options.validate_auth_flags(argparse.Namespace(target="guide", skip_modules=[]))


def test_disabled_payload_only_plugin_update_does_not_require_enabling(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    inactive = update_runtime._RegisteredPluginTarget(None, update_runtime._PluginActivation.INACTIVE)
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {"guide": inactive})
    monkeypatch.setattr(update_runtime_plan, "plan_registered", lambda name, *a, **k:
        update_runtime_plan.RuntimeUpdateStep(name, "runtime_reconcile", installed[name], status="payload-only"))
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: "OK")
    rows = {row["id"]: row for row in owner.inventory()["entries"]}
    assert rows["guide"]["enabled"] == "inactive" and rows["guide"]["updatable"]
    assert owner.update_target("guide") == 0


def test_real_update_parser_routes_inventory_without_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import update_driver_cli

    parser = argparse.ArgumentParser()
    update_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["update", "--inventory", "--json"])
    calls: list[str] = []
    monkeypatch.setattr(owner, "print_inventory", lambda: _record(calls, "read", 0))
    assert update_driver_cli.cmd_update_request(args) == 0
    assert calls == ["read"]
    with pytest.raises(SystemExit):
        update_options.validate_auth_flags(parser.parse_args(["update", "--inventory", "--target", "guide"]))
    with pytest.raises(SystemExit):
        parser.parse_args(["update", "--target-plugin-typo", "guide"])


@pytest.mark.parametrize("target", ["", " ", "../plugin"])
def test_empty_or_invalid_target_is_never_dropped_into_suite(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: pytest.fail("invalid target acquired"))
    args = argparse.Namespace(target=target)
    with pytest.raises(SystemExit):
        update_options.validate_auth_flags(args)
    assert update_options.forwarded_flags(args) == ["--target", target]
    assert update_cli._update_in_plugin_steps(args) == 1


def test_inventory_warnings_stay_on_stderr_not_in_json(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    original = update_runtime._registered_plugin_targets

    def warned() -> dict[str, update_runtime._RegisteredPluginTarget]:
        print("Warning: activation metadata unavailable")
        return original()

    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", warned)
    assert owner.print_inventory() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["contract"] == 1
    assert "activation metadata" in captured.err


def test_payload_only_scope_change_cannot_install_disabled_runtime(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    inactive = update_runtime._RegisteredPluginTarget(None, update_runtime._PluginActivation.INACTIVE)
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {"guide": inactive})
    monkeypatch.setattr(update_runtime_plan, "plan_registered", lambda name, *a, **k:
        update_runtime_plan.RuntimeUpdateStep(name, "runtime_reconcile", installed[name], status="payload-only"))

    def acquire(*args: object, **kwargs: object) -> str:
        (installed["guide"] / "plugin.json").write_text('{"name":"guide","version":"3","runtimeScope":"universal"}')
        return "OK"

    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", acquire)
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", lambda *a: pytest.fail("disabled runtime installed"))
    assert owner.update_target("guide") == 1


def test_target_executes_under_engine_custody_without_legacy_manager_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import __main__ as core

    monkeypatch.setattr(update_cli, "_usable_worktree_manager", lambda: pytest.fail("target probed legacy Manager"))
    calls: list[str] = []
    monkeypatch.setattr(core, "_cmd_update_in_plugin", lambda args: _record(calls, args.target, 0))
    assert update_cli.cmd_update(argparse.Namespace(target="guide")) == 0
    assert calls == ["guide"]


def test_target_authentication_prepares_only_its_owning_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import update_auth_context as auth

    prepared = []
    value = SimpleNamespace(
        prepare=lambda context, **kwargs: prepared.append(context),
        anchor_failed=False, unresolved=False,
    )

    @contextlib.contextmanager
    def session() -> Iterator[SimpleNamespace]:
        yield value

    monkeypatch.setattr(auth, "session", session)
    monkeypatch.setattr(auth, "_marketplace_context", lambda: "unrelated-default")

    def steps(args: argparse.Namespace) -> int:
        value.prepare("selected-target")
        return 0

    assert auth.run_update(argparse.Namespace(target="guide"), steps) == 0
    assert prepared == ["selected-target"]


def test_engine_target_preserves_no_install_fallback_acquisition_policy(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import subprocess
    from agent_worktrees import update_acquisition, update_auth_context

    payload = tmp_path / "agent-worktrees"
    payload.mkdir()
    (payload / "plugin.json").write_text('{"name":"agent-worktrees","version":"2","runtimeScope":"universal"}')
    installed["agent-worktrees"] = payload
    monkeypatch.setattr(update_runtime, "_invocation_update_context", lambda: tmp_path)
    monkeypatch.setattr(owner, "target_plan", lambda name, target:
        update_runtime_plan.RuntimeUpdateStep(name, "engine_runtime", payload, eligible=True))
    monkeypatch.setattr(reconcile, "resolve_copilot", lambda: "synthetic-copilot")
    monkeypatch.setattr(update_auth_context, "blocked", lambda *a: False)
    monkeypatch.setattr(update_auth_context, "child_environment", lambda *a: {})
    monkeypatch.setattr(update_auth_context, "run_acquisition", lambda run, argv, **kwargs:
        run(argv, **{key: value for key, value in kwargs.items() if key != "context"}))
    monkeypatch.setattr(update_acquisition, "_WINDOWS", False)
    calls = []

    def fail(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "plugin agent-worktrees is not installed")

    monkeypatch.setattr(update_acquisition, "_run_update", fail)
    monkeypatch.setattr(update_acquisition, "_run_install", lambda *a, **k: pytest.fail("engine acquired via install fallback"))
    assert owner.update_target("agent-worktrees") == 1
    assert calls == [["synthetic-copilot", "plugin", "update", "agent-worktrees@copilot-extensions"]]


@pytest.mark.parametrize("name", ["efforts", "visions", "customizing-copilot"])
@pytest.mark.parametrize("enabled", [True, False])
def test_shipped_payload_only_manifest_without_scope_remains_updatable(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, enabled: bool,
) -> None:
    payload = tmp_path / name
    payload.mkdir()
    shipped = Path(__file__).resolve().parents[2] / name / "plugin.json"
    data = json.loads(shipped.read_text())
    assert "runtimeScope" not in data
    (payload / "plugin.json").write_text(json.dumps(data))
    installed[name] = payload
    activation = update_runtime._PluginActivation
    target = update_runtime._RegisteredPluginTarget(
        tmp_path, activation.ACTIVE if enabled else activation.INACTIVE,
    )
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {name: target})
    monkeypatch.setattr(update_runtime_plan, "plan_registered", PLAN_REGISTERED)
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: "OK")
    monkeypatch.setattr(update_runtime, "_run_human_installer", lambda *a, **k: pytest.fail("payload-only runtime installed"))
    rows = {row["id"]: row for row in owner.inventory()["entries"]}
    assert rows[name]["kind"] == "none" and rows[name]["updatable"]
    assert rows[name]["selected"] == rows[name]["running"] == "not applicable"
    assert owner.update_target(name) == 0


@pytest.mark.parametrize("scope", [None, 42, "invalid", {}])
def test_malformed_explicit_runtime_scope_is_not_payload_only(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, scope: object,
) -> None:
    (installed["guide"] / "plugin.json").write_text(json.dumps({
        "name": "guide", "version": "2", "runtimeScope": scope,
    }))
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: pytest.fail("invalid scope acquired"))
    rows = {row["id"]: row for row in owner.inventory()["entries"]}
    assert not rows["guide"]["updatable"]
    assert "Invalid runtimeScope" in rows["guide"]["limitation"]
    assert rows["guide"]["payload"] == "2"
    assert owner.update_target("guide") == 1


def test_acquired_runtime_policy_block_is_failure_not_success(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    plans = iter([
        update_runtime_plan.RuntimeUpdateStep("guide", "runtime_reconcile", installed["guide"], status="payload-only"),
        update_runtime_plan.RuntimeUpdateStep("guide", "runtime_reconcile", installed["guide"], status="SKIPPED (machine policy)"),
    ])
    monkeypatch.setattr(owner, "target_plan", lambda *a: next(plans))

    def acquire(*args: object, **kwargs: object) -> str:
        (installed["guide"] / "plugin.json").write_text('{"name":"guide","version":"3","runtimeScope":"machine-gated"}')
        return "OK"

    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", acquire)
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", lambda *a: pytest.fail("policy-blocked runtime executed"))
    assert owner.update_target("guide") == 1


@pytest.mark.parametrize("document", ["[]", "null", '"not-an-object"', "{invalid"])
def test_malformed_manifest_cannot_hide_valid_peer_inventory(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, document: str,
) -> None:
    (installed["guide"] / "plugin.json").write_text(document)
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: pytest.fail("malformed payload acquired"))
    rows = {row["id"]: row for row in owner.inventory()["entries"]}
    assert rows["agent-example"]["payload"] == "2"
    assert rows["guide"]["installed"] and rows["guide"]["payload"] == "unknown"
    assert not rows["guide"]["updatable"] and rows["guide"]["limitation"]
    assert owner.update_target("guide") == 1


@pytest.mark.real_installer_processes
@pytest.mark.parametrize("fault", [
    "missing-interpreter", "incomplete", "wrong-selection", "failed-repair",
])
def test_current_manifest_recovers_selected_runtime_through_target_update(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str,
    record_testsuite_property: Callable[[str, object], None],
) -> None:
    name = "agent-example"
    payload = installed[name]
    scripts = payload / "scripts"
    scripts.mkdir()
    library = Path(__file__).resolve().parents[3] / "libs" / "versioned-runtime"
    for helper in library.glob("*.py"):
        shutil.copyfile(helper, scripts / helper.name)
    root = tmp_path / "selected-runtime"
    slot = root / "versions" / "2"
    slot.mkdir(parents=True)
    venv.EnvBuilder(with_pip=False).create(slot)
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if fault in {"missing-interpreter", "failed-repair"}:
        python.unlink()
    (root / "current-version").write_text("1" if fault == "wrong-selection" else "2")
    (root / "deploy-manifest.json").write_text('{"source":{"version":"2"}}')
    if fault != "incomplete":
        (slot / ".install-complete.json").write_text(json.dumps({
            "version": "2", "completed_at": "2026-01-01", "pid": 0,
        }))
    state = root / "config.json"
    state.write_text('{"preserved":true}')
    installer = scripts / "fixture-install.py"
    installer.write_text(
        ("raise SystemExit(7)\n" if fault == "failed-repair" else "")
        + "import json, pathlib, venv\n"
        f"root = pathlib.Path({str(root)!r})\n"
        "slot = root / 'versions' / '2'\n"
        "venv.EnvBuilder(with_pip=False).create(slot)\n"
        "(slot / '.install-complete.json').write_text(json.dumps({\n"
        "    'version': '2', 'completed_at': '2026-01-01', 'pid': 0}))\n"
        "(root / 'current-version').write_text('2')\n"
        "(root / 'installer-ran').write_text('repaired')\n",
    )
    if os.name == "nt":
        script = scripts / "install.ps1"
        script.write_text(
            "& '" + sys.executable.replace("'", "''") + "' -I -B '"
            + str(installer).replace("'", "''") + "'\nexit $LASTEXITCODE\n",
        )
    else:
        script = scripts / "install.sh"
        script.write_text(
            "set -e\n" + shlex.quote(sys.executable) + " -I -B "
            + shlex.quote(str(installer)) + "\n",
        )
    monkeypatch.setattr(update_runtime_plan, "plan_registered", PLAN_REGISTERED)
    monkeypatch.setattr(reconcile, "runtime_deployed_version", DEPLOYED_VERSION)
    monkeypatch.setattr(reconcile, "runtime_installer_environment", lambda *a: (dict(os.environ), root))
    monkeypatch.setattr(update_runtime, "_machine_gate_blocks", lambda *a: False)
    monkeypatch.setattr(config, "detect_platform", lambda: "windows" if os.name == "nt" else "linux")
    monkeypatch.setattr(update_runtime, "_installer_timeout", lambda *a: 30)
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda *a, **k: "OK")
    probe = update_runtime_plan._runtime_footprint_current
    timings = []

    def measured(step: update_runtime_plan.RuntimeUpdateStep) -> bool:
        started = time.monotonic()
        try:
            return probe(step)
        finally:
            timings.append(time.monotonic() - started)

    monkeypatch.setattr(update_runtime_plan, "_runtime_footprint_current", measured)
    result = owner.update_target(name)
    if fault == "failed-repair":
        assert result == 1
        assert not python.exists() and not (root / "installer-ran").exists()
        assert state.read_text() == '{"preserved":true}'
        assert len(timings) == 2
        record_testsuite_property(f"footprint_probe_seconds_{fault}", json.dumps(timings))
        return
    assert result == 0
    assert (root / "installer-ran").is_file()
    observed = subprocess.run(
        [str(python), "-I", "-B", "-c", "import sys; print(sys.prefix)"],
        capture_output=True, text=True, timeout=10,
    )
    assert observed.returncode == 0, observed.stderr
    assert Path(observed.stdout.strip()) == slot
    assert (root / "current-version").read_text() == "2"
    assert state.read_text() == '{"preserved":true}'
    (root / "installer-ran").unlink()
    before = {p: p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    assert owner.update_target(name) == 0
    assert not (root / "installer-ran").exists()
    assert before == {p: p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    assert len(timings) == 4
    record_testsuite_property(f"footprint_probe_seconds_{fault}", json.dumps(timings))


@pytest.mark.skipif(os.name == "nt", reason="POSIX actual-installer fixture; native Windows remains separate")
def test_real_selected_installer_publishes_version_without_unrelated_effects(
    installed: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    name = "agent-example"
    selected = tmp_path / "selected-runtime"
    selected.mkdir()
    manifest = selected / "deploy-manifest.json"
    manifest.write_text('{"source":{"version":"1"}}')
    script = installed[name] / "scripts" / "install.sh"
    script.parent.mkdir()
    code = "import pathlib; pathlib.Path(" + repr(str(manifest)) + ").write_text('{\"source\":{\"version\":\"2\"}}')"
    script.write_text("set -e\n[ \"$1\" = update ]\n" + shlex.quote(sys.executable) + " -c " + shlex.quote(code) + "\n")
    monkeypatch.setattr(update_runtime_plan, "plan_registered", PLAN_REGISTERED)
    monkeypatch.setattr(reconcile, "runtime_deployed_version", DEPLOYED_VERSION)
    monkeypatch.setattr(reconcile, "runtime_installer_environment", lambda *a: (dict(os.environ), selected))
    monkeypatch.setattr(update_runtime, "_machine_gate_blocks", lambda *a: False)
    monkeypatch.setattr(update_runtime, "_installer_timeout", lambda *a: 30)
    acquisition: list[str] = []
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda target, *a, **k: _record(acquisition, target, "OK"))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert owner.update_target(name) == 0
    assert acquisition == [name]
    assert DEPLOYED_VERSION(name, root=selected) == "2"
    assert {p: p.read_bytes() for p in before if p != manifest} == {p: b for p, b in before.items() if p != manifest}
