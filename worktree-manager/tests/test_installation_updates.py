"""Manager composes owner facts and durable requests without widening targets."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from update_driver import RequestSpec

from worktree_manager import installation_updates as ui
from worktree_manager import __main__ as manager
from worktree_manager import agent_plugin_runtime, catalog, discovery, self_install, update_driver_cli, update_orchestration

READ_OPERATIONS = ui._operations
RESOLVE_ENGINE_INVOCATION = agent_plugin_runtime.resolve_installed_plugin_invocation


def test_configuration_child_preserves_sealed_runtime() -> None:
    assert ui.configuration_pivot().list_cmd[:4] == (
        sys.executable, "-B", "-m", "worktree_manager.installation_updates",
    )


@pytest.fixture
def inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("BOOTSTRAP_KILLSWITCH_STATE_FILE", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setattr(self_install, "manager_repo", lambda root: "https://example.invalid/suite.git")
    monkeypatch.setattr(self_install, "manager_ref", lambda root: "selected")
    monkeypatch.setattr(self_install, "current_version", lambda root: "1")
    monkeypatch.setattr(catalog, "load_catalog", lambda: SimpleNamespace(plugins=[
        SimpleNamespace(name="absent", summary="not installed"),
    ]))
    monkeypatch.setattr(discovery, "discover", lambda **k: SimpleNamespace(
        plugins=[SimpleNamespace(name="guide", description="Payload only")], detail="fixture catalog", kind="checkout",
    ))
    from plugin_resolve import inventory as plugin_inventory
    monkeypatch.setattr(plugin_inventory, "installed_item", lambda *a: {"reference": {}})
    monkeypatch.setattr(ui, "_operations", lambda **kwargs: {})
    owner_row = {
        "id": "guide", "title": "Guide", "kind": "none", "enabled": "active", "installed": True,
        "payload": "2", "selected": "not applicable", "running": "not applicable",
        "source": "guide@example", "updatable": True, "limitation": "",
    }
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {"contract": 1, "entries": [dict(owner_row)]})
    return owner_row


def test_complete_inventory_separates_known_payload_runtime_and_running(inventory: dict[str, Any]) -> None:
    rows = {row["id"]: row for row in ui.inventory()["entries"]}
    assert set(rows) == {
        "worktree-manager", "guide", "absent", "manager-automatic-maintenance",
        "default-automatic-updates",
    }
    assert rows["worktree-manager"]["selected"] == "1"
    assert "daemon unknown" in rows["worktree-manager"]["running"]
    assert rows["guide"]["payload"] == "2"
    assert not rows["absent"]["updatable"]
    assert "setup/enablement" in rows["absent"]["card"]["body"]


def test_old_owner_is_actionable_not_a_suite_fallback(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {})
    rows = {row["id"]: row for row in ui.inventory()["entries"]}
    assert not rows["guide"]["updatable"]
    assert "targeted-update" in rows["guide"]["limitation"]
    monkeypatch.setattr(update_driver_cli, "cmd_update_request", lambda *a: pytest.fail("old owner submitted"))
    assert ui.submit("guide") == 1


@pytest.mark.parametrize("payload", [
    {"contract": True, "entries": []}, {"contract": 1, "entries": ["invalid"]},
    {"contract": 1, "entries": [{"id": "worktree-manager"}]},
])
def test_malformed_owner_keeps_manager_and_unknown_components_inspectable(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any],
) -> None:
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: payload)
    rows = {row["id"]: row for row in ui.inventory()["entries"]}
    assert rows["worktree-manager"]["updatable"]
    assert rows["guide"]["installed"] == "unknown" and not rows["guide"]["updatable"]


def test_history_failure_is_unknown_not_idle_or_success(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ui, "_operations", lambda **kwargs: (_ for _ in ()).throw(ValueError("unreadable journal")))
    rows = ui.inventory()["entries"]
    assert all(
        row["activity"] == "unknown" for row in rows
        if row["id"] not in {"manager-automatic-maintenance", "default-automatic-updates"}
    )
    assert next(row for row in rows if row.get("maintenance_control"))["activity"] == "allowed"
    assert "unreadable journal" in rows[0]["card"]["body"]


@pytest.mark.parametrize("origin", ["packaged", "checkout"])
@pytest.mark.parametrize("error", [OSError("read denied"), ValueError("malformed catalog")])
def test_independent_catalog_read_failure_keeps_manager_and_owner_rows(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch, origin: str, error: Exception,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(catalog if origin == "packaged" else discovery,
                        "load_catalog" if origin == "packaged" else "discover", fail)
    result = ui.inventory()
    rows = {row["id"]: row for row in result["entries"]}
    assert rows["worktree-manager"]["updatable"] and rows["guide"]["payload"] == "2"
    assert "catalog unavailable" in result["summary"]["banner_text"].lower()


def test_submit_revalidates_and_forwards_only_selected_target(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    def submit(args: list[str]) -> int:
        calls.append(args)
        return 0
    monkeypatch.setattr(update_driver_cli, "cmd_update_request", submit)
    assert ui.submit("guide") == 0
    assert calls == [["--target", "guide", "--detach", "--json"]]
    inventory["updatable"] = False
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {"contract": 1, "entries": [inventory]})
    assert ui.submit("guide") == 1
    assert len(calls) == 1


def test_diagnostic_refuses_unrelated_component_target(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager import doctor_cli

    monkeypatch.setattr(ui.engine_client, "accept_inherited_engine_command", lambda: "")
    monkeypatch.setattr(
        doctor_cli, "cmd_doctor", lambda *args: pytest.fail("unrelated target reached Manager diagnostics"),
    )
    with pytest.raises(SystemExit) as error:
        ui.main(["doctor", "guide"])
    assert error.value.code == 2


@pytest.fixture
def engine_cells(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> SimpleNamespace:
    contexts = {
        name: {
            "COPILOT_EXTENSIONS_CONTEXT": str(tmp_path / name / "install.json"),
            "AGENT_WORKTREES_UPDATE_CONTEXT": str(tmp_path / name / "project"),
            "AGENT_WORKTREES_PAYLOAD_ROOT": str(tmp_path / name / "payload"),
        }
        for name in ("cell-a", "cell-b")
    }
    for context in contexts.values():
        Path(context["AGENT_WORKTREES_UPDATE_CONTEXT"]).mkdir(parents=True)
    roots = {name: tmp_path / name / "runtime" for name in contexts}
    selected: list[str] = []
    resolutions: list[dict[str, str]] = []

    def resolve(
        plugin: str, *, environment: dict[str, str], allow_shared_application: bool = False,
    ) -> tuple[list[str], Path] | None:
        assert plugin == "agent-worktrees"
        assert allow_shared_application
        resolutions.append(dict(environment))
        for name, context in contexts.items():
            if all(environment.get(key) == value for key, value in context.items()):
                return (["/fixture/engine"], roots[name])
        return None

    def select(name: str) -> None:
        selected[:] = [name]
        for key, value in contexts[name].items():
            monkeypatch.setenv(key, value)

    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_invocation", resolve)
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {
        "contract": 1, "execution_source": str(roots[selected[0]]),
        "entries": [dict(inventory)],
    })
    select("cell-a")
    return SimpleNamespace(select=select, contexts=contexts, resolutions=resolutions, roots=roots)


@pytest.fixture
def manager_request(
    engine_cells: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[SimpleNamespace, list[RequestSpec]]:
    import update_driver

    calls: list[RequestSpec] = []
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    request = SimpleNamespace(
        id="targeted-request", state="pending", exit_code=None, error=None,
        log_path=tmp_path / "targeted.log",
    )

    def enqueue(spec: RequestSpec, **kwargs: Any) -> SimpleNamespace:
        calls.append(spec)
        request.spec = spec
        return request

    monkeypatch.setattr(ui, "_operations", READ_OPERATIONS)
    monkeypatch.setattr(update_driver_cli, "_source_key", lambda: "manager-source")
    monkeypatch.setattr(update_driver, "runtime_command", lambda module, args=(): (("/fixture/python", "-m", module, *args), {}))
    monkeypatch.setattr(update_driver, "enqueue", enqueue)
    monkeypatch.setattr(update_driver, "status", lambda **kwargs: (request,) if calls else ())
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *a, **k: None)
    monkeypatch.setattr(update_driver, "wait", lambda *a, **k: pytest.fail("detached submission waited"))
    monkeypatch.setattr(ui.engine_client, "run_engine_passthrough", lambda *a, **k:
        pytest.fail("plugin submission bypassed Manager admission"))
    return request, calls


def _submit_automatic(target: str) -> int:
    return update_driver_cli.cmd_update_request(["--target", target, "--auto", "--detach", "--json"])


def test_automatic_plugin_submission_uses_the_manager_durable_admission_boundary(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], engine_cells: SimpleNamespace,
) -> None:
    request, calls = manager_request
    assert _submit_automatic("guide") == 0
    assert len(calls) == 1 and calls[0].backend == "manager"
    assert calls[0].argv == ("--target", "guide", "--auto")
    assert calls[0].source == "manager-source"
    assert all(dict(calls[0].context)[key] == value for key, value in engine_cells.contexts["cell-a"].items())
    for state, exit_code, activity, error in (
        ("pending", None, "queued", None),
        ("running", None, "running", None),
        ("completed", 1, "failed", "selected payload build failed"),
        ("completed", 0, "succeeded", None),
    ):
        request.state, request.exit_code, request.error = state, exit_code, error
        progress = f"Selected guide update: {activity}"
        request.log_path.write_text(progress, encoding="utf-8")
        row = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
        assert row["activity"] == activity
        assert row["card"]["status"] == activity
        body = row["card"]["body"]
        assert progress in body and request.id in body
        operation = json.loads(body.split("Durable operation: ", 1)[1].split("\n\n", 1)[0])
        assert operation["exit_code"] == exit_code and operation["error"] == error
        assert operation["log"] == str(request.log_path)
        engine_cells.select("cell-b")
        foreign = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
        assert foreign["activity"] == "idle"
        assert "Durable operation:" not in foreign["card"]["body"]
        assert progress not in foreign["card"]["body"]
        assert engine_cells.resolutions[-1] == dict(calls[0].context)
        engine_cells.select("cell-a")

    for spec in (
        replace(calls[0], source="foreign-manager-source"),
        replace(calls[0], backend="foreign-backend"),
        replace(calls[0], backend="engine"),
    ):
        request.spec = spec
        row = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
        assert row["activity"] == "idle"
        assert "Durable operation:" not in row["card"]["body"]


def test_same_automatic_plugin_submissions_refresh_only_their_addressed_engine_cell(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], engine_cells: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver

    request, calls = manager_request
    request.id = "cell-a-request"
    assert _submit_automatic("guide") == 0
    first = SimpleNamespace(**vars(request))
    first.state, first.exit_code, first.error = "completed", 1, "cell-a build failed"
    engine_cells.select("cell-b")
    request.id = "cell-b-request"
    assert _submit_automatic("guide") == 0
    request.state = "running"
    assert calls[0].source == calls[1].source == "manager-source"
    assert dict(calls[0].context) != dict(calls[1].context)
    monkeypatch.setattr(update_driver, "status", lambda **kwargs: (first, request))
    for cell, activity, expected, excluded in (
        ("cell-b", "running", request.id, first.id),
        ("cell-a", "failed", first.id, request.id),
    ):
        engine_cells.select(cell)
        row = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
        assert row["activity"] == activity
        assert expected in row["card"]["body"]
        assert excluded not in row["card"]["body"]
    request.state, request.exit_code = "completed", 0
    engine_cells.select("cell-b")
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["activity"] == "succeeded"


@pytest.mark.parametrize("key,value", [
    ("WORKTREE_MANAGER_ENGINE_CMD", "alternate-engine"),
    ("WORKTREE_MANAGER_ENGINE_ARGV", '["alternate-engine"]'),
])
def test_saved_engine_override_is_not_attributed_to_the_default_installation(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], engine_cells: SimpleNamespace,
    key: str, value: str,
) -> None:
    request, calls = manager_request
    assert _submit_automatic("guide") == 0
    request.spec = replace(calls[0], context=tuple({**dict(calls[0].context), key: value}.items()))
    request.state, request.exit_code = "completed", 0
    request.log_path.write_text("override completion", encoding="utf-8")
    row = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
    assert row["activity"] == "unknown"
    assert "override" in row["card"]["body"]
    assert "override completion" not in row["card"]["body"]
    assert not engine_cells.resolutions


@pytest.mark.parametrize("valid", [False, True])
def test_history_resolves_each_distinct_saved_context_once_per_refresh(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], engine_cells: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch, valid: bool,
) -> None:
    import update_driver

    request, calls = manager_request
    assert _submit_automatic("guide") == 0
    requests = tuple(
        SimpleNamespace(
            **{**vars(request), "id": f"request-{index}", "state": "completed", "exit_code": 0,
               "spec": replace(
                   calls[0], argv=("--target", f"guide-{index}"),
                   context=calls[0].context if valid else (),
               )},
        )
        for index in range(3)
    )
    monkeypatch.setattr(update_driver, "status", lambda **kwargs: requests)
    root = str(engine_cells.roots["cell-a"])
    for refresh in (1, 2):
        operations = READ_OPERATIONS(engine_source=root)
        assert len(operations) == 3
        assert all(row["state"] == ("succeeded" if valid else "unknown") for row in operations.values())
        assert len(engine_cells.resolutions) == refresh


@pytest.mark.parametrize("context", [
    (), (("COPILOT_EXTENSIONS_CONTEXT", "malformed-context"),),
    (("COPILOT_EXTENSIONS_CONTEXT", "/foreign/install.json"),),
])
def test_unattributable_plugin_context_is_unknown_without_progress_or_ambient_fallback(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], engine_cells: SimpleNamespace,
    context: tuple[tuple[str, str], ...],
) -> None:
    request, calls = manager_request
    assert _submit_automatic("guide") == 0
    request.spec = replace(calls[0], context=context)
    request.state, request.exit_code = "completed", 0
    request.log_path.write_text("unattributed completion details", encoding="utf-8")
    engine_cells.select("cell-b")
    result = ui.inventory()
    rows = {row["id"]: row for row in result["entries"]}
    assert rows["guide"]["activity"] == "unknown"
    body = rows["guide"]["card"]["body"]
    assert "Durable update attribution unavailable" in body
    assert "unattributed completion details" not in body
    assert str(request.log_path) not in body
    assert rows["worktree-manager"]["activity"] == "idle"
    assert engine_cells.resolutions == [dict(context)]


def test_manager_only_history_does_not_depend_on_engine_cell_or_saved_context(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], engine_cells: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver

    request, calls = manager_request
    assert ui.submit("worktree-manager") == 0
    request.state, request.exit_code = "completed", 0
    request.spec = replace(calls[0], context=())
    plugin = SimpleNamespace(**vars(request))
    plugin.spec = replace(request.spec, argv=("--target", "guide"))
    plugin.id = "unattributable-plugin-request"
    monkeypatch.setattr(update_driver, "status", lambda **kwargs: (request, plugin))
    engine_cells.select("cell-b")
    rows = {row["id"]: row for row in ui.inventory()["entries"]}
    row = rows["worktree-manager"]
    assert row["activity"] == "succeeded"
    assert request.id in row["card"]["body"]
    assert rows["guide"]["activity"] == "unknown"
    assert engine_cells.resolutions == [{}]


def test_default_root_submission_history_uses_real_resolver_without_inheriting_cell_selection(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from _installation_context_fixtures import namespaced_fixture, patch_profile, write_json, write_slot

    request, calls = manager_request
    home = tmp_path / "account"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for key in update_driver_cli._CONTEXT_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ui.engine_client, "inherited_engine_command", lambda: None)
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_invocation", RESOLVE_ENGINE_INVOCATION)
    patch_profile(monkeypatch, agent_plugin_runtime, home)
    context_owner = agent_plugin_runtime._load_installation_context()
    monkeypatch.setattr(agent_plugin_runtime, "_load_installation_context", lambda: context_owner)
    # This fixture models an ordinary profile, not native WSL registration.
    monkeypatch.setattr(context_owner, "_is_wsl_guest", lambda: False)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    root = home / ".agent-worktrees"
    write_slot(root / "versions" / "1.0.0", windows=os.name == "nt")
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    write_json(root / "deploy-manifest.json", {
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    })
    invocation = RESOLVE_ENGINE_INVOCATION("agent-worktrees", environment={})
    assert invocation is not None and invocation[1] == root
    selected = [str(invocation[1].resolve())]
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {
        "contract": 1, "execution_source": selected[0], "entries": [{
            "id": "guide", "title": "Guide", "kind": "none", "enabled": "active",
            "installed": True, "payload": "2", "selected": "not applicable",
            "running": "not applicable", "source": "fixture", "updatable": True, "limitation": "",
        }],
    })
    assert _submit_automatic("guide") == 0
    assert dict(calls[0].context) == {
        "WORKTREE_MANAGER_ROOT": str((home / ".worktree-manager").resolve()),
    }
    for state, exit_code, activity in (
        ("pending", None, "queued"), ("running", None, "running"),
        ("completed", 1, "failed"), ("completed", 0, "succeeded"),
    ):
        request.state, request.exit_code = state, exit_code
        assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["activity"] == activity

    install, _python = namespaced_fixture(home, windows=os.name == "nt")
    write_json(home / ".copilot-extensions" / "installation-mode.json", {
        "schema": "copilot-extensions.installation-mode", "version": 1,
        "installationMode": {"enabled": True},
    })
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    monkeypatch.setenv("AGENT_HOME", str(home / "foreign-override"))
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_CONTEXT", str(home / "cell-project"))
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(home / "payload"))
    cell = RESOLVE_ENGINE_INVOCATION("agent-worktrees")
    assert cell is not None and cell[1] == install.parent
    isolated = RESOLVE_ENGINE_INVOCATION("agent-worktrees", environment={})
    assert isolated is not None and isolated[1] == invocation[1]
    assert isolated[0][0] == invocation[0][0]
    assert isolated[0][-2:] == invocation[0][-2:]
    selected[0] = str(cell[1].resolve())
    row = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
    assert row["activity"] == "idle" and "Durable operation:" not in row["card"]["body"]
    selected[0] = str(root.resolve())
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["activity"] == "succeeded"
    request.spec = replace(calls[0], context=(("COPILOT_EXTENSIONS_CONTEXT", str(home / "missing.json")),))
    row = next(row for row in ui.inventory()["entries"] if row["id"] == "guide")
    assert row["activity"] == "unknown"
    assert "Durable update attribution unavailable" in row["card"]["body"]


def test_targeted_history_uses_the_selected_application_engine(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import update_driver
    from agent_worktrees import update_driver_cli as engine_receiver
    from _installation_context_fixtures import patch_profile, write_json, write_slot

    request, calls = manager_request
    home = tmp_path / "profile"
    state = tmp_path / "state"
    suite = state / ".copilot-extensions"
    app = suite / "apps" / "agent-worktrees"
    legacy = state / ".agent-worktrees"
    for root in (legacy, app):
        write_slot(root / "versions" / "1.0.0", windows=os.name == "nt")
        (root / "current-version").write_text("1.0.0", encoding="utf-8")
    write_json(legacy / "deploy-manifest.json", {
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    })
    write_json(app / "versions" / "1.0.0" / "application.json", {"name": "agent-worktrees"})
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    profile_selector = home / ".copilot-extensions" / "install-footprint"
    profile_selector.parent.mkdir(parents=True)
    profile_selector.write_text("new\n", encoding="utf-8")
    patch_profile(monkeypatch, agent_plugin_runtime, home)
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_invocation", RESOLVE_ENGINE_INVOCATION)
    profile_key = "USERPROFILE" if os.name == "nt" else "HOME"
    monkeypatch.setenv(profile_key, str(home))
    monkeypatch.setenv("AGENT_HOME", str(state))
    for key in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_WORKTREES_UPDATE_CONTEXT", "AGENT_WORKTREES_PAYLOAD_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ui.engine_client, "inherited_engine_command", lambda: None)
    monkeypatch.delenv("COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_TOOLCHAIN_REQUEST", raising=False)
    monkeypatch.chdir(tmp_path)
    assert _submit_automatic("guide") == 0
    context = calls[0].context
    assert profile_key not in dict(context)
    with update_driver_cli._request_environment(context), engine_receiver._execution_context(context):
        assert os.environ[profile_key] == str(home)
        command = ui.engine_client.installed_engine_command()
        assert command is not None and Path(command[0]).is_relative_to(app)
    queue_root = home / ".copilot-extensions" / "update-driver"
    monkeypatch.setattr(update_driver, "default_root", lambda: queue_root)

    def status(*, root: Path) -> tuple[SimpleNamespace, ...]:
        assert root == queue_root
        return (request,)

    monkeypatch.setattr(update_driver, "status", status)
    monkeypatch.setenv(profile_key, str(tmp_path / "viewer"))
    request.state, request.exit_code = "completed", 0
    assert READ_OPERATIONS(engine_source=str(app.resolve()))["guide"]["state"] == "succeeded"
    assert "guide" not in READ_OPERATIONS(engine_source=str(legacy.resolve()))
    assert os.environ[profile_key] == str(tmp_path / "viewer")


def test_missing_engine_identity_reports_plugin_unknown_without_affecting_manager(
    manager_request: tuple[SimpleNamespace, list[RequestSpec]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _submit_automatic("guide") == 0
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {"contract": 1, "entries": []})
    rows = {row["id"]: row for row in ui.inventory()["entries"]}
    assert rows["guide"]["activity"] == "unknown"
    assert "did not report its installation identity" in rows["guide"]["card"]["body"]
    assert rows["worktree-manager"]["activity"] == "idle"


def test_public_manager_plugin_target_refuses_unsupported_source_before_submission(
    inventory: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import update_driver
    from worktree_manager.runtime_source_config import RuntimeSource, configured_source, set_source

    root = self_install.default_root()
    root.mkdir()
    set_source(RuntimeSource(channel="dev", allow_dev=True), root=root)
    assert configured_source().channel == "dev"
    baseline = (root / "config.toml").read_bytes()
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver, "enqueue", lambda *a, **k: pytest.fail("unsupported source queued"))
    monkeypatch.setattr(ui.engine_client, "run_engine_passthrough", lambda *a, **k: pytest.fail("source policy bypassed"))
    assert manager.main(["update", "--target", "guide", "--detach", "--json"]) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["state"] == "unavailable"
    assert "source-backed execution is unavailable through this targeted/bootstrap/repair entry point" in receipt["error"]
    assert (root / "config.toml").read_bytes() == baseline


def test_explicit_headless_engine_submission_uses_canonical_no_window_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_procutil

    seen: dict[str, Any] = {}
    monkeypatch.setattr(ui.engine_client, "engine_base_command", lambda: ["synthetic-engine"])
    monkeypatch.setattr(agent_procutil, "no_window_kwargs", lambda: {"creationflags": 0x08000000})
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs:
        seen.update(argv=argv, **kwargs) or SimpleNamespace(returncode=0))
    assert ui.engine_client.run_engine_passthrough(
        None, ["update", "--target", "guide", "--detach"], headless=True,
    ) == 0
    assert seen["creationflags"] == 0x08000000
    if os.name == "nt":
        assert seen["stdout"] is sys.stdout and seen["stderr"] is sys.stderr


@pytest.mark.parametrize("target", ["guide", "worktree-manager"])
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("compatibility_flags", [
    [], ["--no-anchor-sync", "--no-prune-pivots"],
])
def test_target_bypasses_bootstrap_and_suite_orchestration(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch, target: str,
    automatic: bool, compatibility_flags: list[str],
) -> None:
    from worktree_manager import update_bootstrap

    monkeypatch.setattr(update_bootstrap, "prepare_update", lambda *a: pytest.fail("target entered suite bootstrap"))
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *a: True)
    monkeypatch.setattr(self_install, "self_update", lambda **k: SimpleNamespace(
        action="already-current", cutover=None, reason="", version="1",
    ) if target == "worktree-manager" else pytest.fail("plugin updated Manager"))
    calls: list[tuple[str | None, list[str]]] = []
    def passthrough(project: str | None, args: list[str]) -> int:
        calls.append((project, args))
        return 0
    monkeypatch.setattr(ui.engine_client, "run_engine_passthrough", passthrough)
    mode = ["--auto"] if automatic else []
    assert manager._cmd_update(["--target=" + target, *mode, *compatibility_flags]) == 0
    assert calls == ([] if target == "worktree-manager" else [
        (None, ["update", "--no-manager", "--target", "guide", *mode, *compatibility_flags]),
    ])


def test_targeted_manager_accepts_inert_controller_override(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(self_install, "self_update", lambda **_kwargs: SimpleNamespace(
        action="already-current", cutover=None, reason="", version="1",
    ))
    assert manager._cmd_update([
        "--target", "worktree-manager", "--no-project-controller",
    ]) == 0


@pytest.mark.parametrize("cutover", [
    {"action": "error", "reason": "synthetic cutover lease busy"},
    {"action": "cutover", "result": {"ok": False, "reason": "synthetic cutover lease busy"}},
])
def test_manager_cutover_failure_keeps_actionable_owner_detail(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], cutover: dict[str, Any],
) -> None:
    monkeypatch.setattr(self_install, "self_update", lambda **kwargs: SimpleNamespace(
        action="updated", cutover=cutover, reason="", version="2",
    ))
    monkeypatch.setattr(ui.engine_client, "run_engine_passthrough", lambda *a, **k: pytest.fail("Manager-only failure updated plugins"))
    assert manager._cmd_update(["--target", "worktree-manager"]) != 0
    output = capsys.readouterr()
    assert "synthetic cutover lease busy" in output.out + output.err


@pytest.mark.parametrize("flags", [
    ["--force"], ["--force-runtime", "guide"], ["--skip-modules"], ["--repair-engine", "source"],
    ["--engine-acquisition-timeout", "120"],
])
def test_target_rejects_widening_or_repair_flags(flags: list[str]) -> None:
    with pytest.raises(SystemExit):
        update_driver_cli.parse_options(["--target", "guide", *flags])


@pytest.mark.parametrize("arguments", [
    ["--target", ""], ["--target="], ["--target", " "],
])
def test_manager_rejects_empty_target_before_submission(arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        update_driver_cli.parse_options(arguments)


def test_durable_history_distinguishes_acceptance_running_failure_and_completion(
    inventory: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver

    monkeypatch.setattr(ui, "_operations", READ_OPERATIONS)
    monkeypatch.setattr(update_driver_cli, "_source_key", lambda: "selected-source")
    spec = SimpleNamespace(backend="engine", source="selected-source", argv=("--target", "guide"))
    log = tmp_path / "operation.log"
    log.write_text("Building selected guide payload")
    request = SimpleNamespace(spec=spec, id="fixture-operation", state="pending", exit_code=None, error=None, log_path=log)
    monkeypatch.setattr(update_driver, "status", lambda **kwargs: (request,))
    def read() -> dict[str, dict[str, Any]]:
        return ui._operations(engine_source="selected-source")

    assert read()["guide"]["state"] == "queued"
    request.unresolved = True
    assert read()["guide"]["state"] == "blocked"
    assert "requires recovery" in read()["guide"]["error"]
    request.unresolved = False
    request.state = "running"
    assert "Building selected" in read()["guide"]["progress"]
    spec.argv = ("--target=other", "--target=guide")
    assert read()["guide"]["state"] == "running"
    spec.argv = ("--target=other", "--target", "guide")
    assert read()["guide"]["state"] == "running"
    request.state, request.exit_code = "completed", 1
    assert read()["guide"]["state"] == "failed"
    request.exit_code = 0
    assert read()["guide"]["state"] == "succeeded"
    spec.source = "other-installation"
    assert read() == {}


@pytest.mark.parametrize("shape", ["reference", "inventory"])
def test_known_roster_uses_both_canonical_marketplace_result_shapes(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch, shape: str,
) -> None:
    import plugin_resolve
    from plugin_resolve import inventory as plugin_inventory

    result = {shape: {"marketplace_root" if shape == "reference" else "catalog_root": "/synthetic/catalog"}}
    monkeypatch.setattr(plugin_inventory, "installed_item", lambda *a: result)
    monkeypatch.setattr(plugin_resolve, "load_marketplace", lambda path: SimpleNamespace(plugins={"catalog-only": object()}))
    rows = {row["id"]: row for row in ui.inventory()["entries"]}
    assert "catalog-only" in rows and not rows["catalog-only"]["updatable"]


def test_engine_history_is_attributed_only_to_selected_execution_source(
    inventory: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver

    monkeypatch.setattr(ui, "_operations", READ_OPERATIONS)
    monkeypatch.setattr(update_driver_cli, "_source_key", lambda: "manager-source")
    request = SimpleNamespace(
        spec=SimpleNamespace(backend="engine", source="/selected/engine", argv=("--target=guide",)),
        id="engine-operation", state="running", exit_code=None, error=None, log_path=tmp_path / "log",
    )
    monkeypatch.setattr(update_driver, "status", lambda **kwargs: (request,))
    monkeypatch.setattr(ui.engine_client, "run_json", lambda *a, **k: {
        "contract": 1, "execution_source": "/selected/engine", "entries": [dict(inventory)],
    })
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["activity"] == "running"
    request.state, request.exit_code = "completed", 1
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["activity"] == "failed"
    request.spec.source = "/other/engine"
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["activity"] == "idle"


def test_durable_submission_uses_existing_owner_not_an_observer_queue(
    inventory: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import update_driver

    request = SimpleNamespace(id="fixture-request", state="pending", exit_code=None, error=None, log_path=tmp_path / "log")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver_cli, "_source_key", lambda: "fixture-source")
    monkeypatch.setattr(update_driver, "runtime_command", lambda module, args=(): (("/fixture/python", "-m", module, *args), {}))
    monkeypatch.setattr(update_driver, "enqueue", lambda spec, **k: seen.update(spec=spec) or request)
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *a, **k: seen.update(worker=True))
    monkeypatch.setattr(update_driver, "wait", lambda *a, **k: pytest.fail("detached UI waited or cancelled owner"))
    assert ui.submit("worktree-manager") == 0
    assert seen["spec"].argv == ("--target", "worktree-manager")
    assert seen["worker"]
    assert json.loads(capsys.readouterr().out)["state"] == "pending"


def test_refreshed_inventory_uses_owner_version_not_receipt_success(inventory: dict[str, Any]) -> None:
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["payload"] == "2"
    inventory["payload"] = "3"
    assert next(row for row in ui.inventory()["entries"] if row["id"] == "guide")["payload"] == "3"


@pytest.mark.parametrize("suite_budget", [None, "120"])
def test_real_detached_target_request_survives_submitter_exit_and_retains_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite_budget: str | None,
) -> None:
    import update_driver
    from agent_procutil import no_window_kwargs

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    events = tmp_path / "events.jsonl"
    monkeypatch.setenv("UPDATE_DRIVER_TEST_EVENTS", str(events))
    if suite_budget is not None:
        from worktree_manager.engine_acquisition_budget import TIMEOUT_ENV
        monkeypatch.setenv(TIMEOUT_ENV, suite_budget)
    fixture = Path(__file__).parent / "fixtures" / "update_driver_cli.py"
    result = subprocess.run(
        [sys.executable, str(fixture), "submit", "--detach", "--json", "--target", "worktree-manager"],
        timeout=20, capture_output=True, text=True, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    request = update_driver.wait(receipt["request_id"], timeout=20)
    assert request.state == "completed" and request.exit_code == 6
    assert request.spec.argv == ("--target", "worktree-manager")
    records = [json.loads(line) for line in events.read_text().splitlines()]
    assert records[0]["arguments"] == ["--target", "worktree-manager"]
    assert records[-1]["phase"] == "end"
    assert records[0]["pid"] != os.getpid()


def test_real_inventory_cli_uses_selected_provider_and_no_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import run_owned

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    engine = tmp_path / "engine.py"
    engine.write_text(
        "import json,sys\n"
        "assert sys.argv[1:]==['update','--inventory','--json'], sys.argv\n"
        "print(json.dumps({'contract':1,'entries':[{'id':'fixture-guide','title':'Fixture guide',"
        "'kind':'none','installed':True,'enabled':'active','payload':'3','selected':'not applicable',"
        "'running':'not applicable','source':'synthetic owner','updatable':True,'limitation':''}]}))\n"
    )
    before = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
    result = run_owned([
        sys.executable, "-m", "worktree_manager.installation_updates",
        "--engine-argv", json.dumps([sys.executable, str(engine)]), "list",
    ], timeout=20)
    assert result.returncode == 0, result.stderr
    row = next(row for row in json.loads(result.stdout)["entries"] if row["id"] == "fixture-guide")
    assert row["payload"] == "3" and row["running"] == "not applicable"
    assert before == {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
