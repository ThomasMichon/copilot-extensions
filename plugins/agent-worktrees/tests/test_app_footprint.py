from __future__ import annotations

from collections.abc import Iterator
import json
import importlib
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from agent_worktrees import app_footprint, config, registry_paths, status_monitor_cutover, status_monitor_runtime

REPO = Path(__file__).resolve().parents[3]

@pytest.fixture
def copied_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    profile, suite = tmp_path / "home", tmp_path / "suite"
    local = profile / ".copilot-extensions"
    local.mkdir(parents=True)
    slot = suite / "apps" / "agent-worktrees" / "versions" / "1.0"
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    module = prefix / "app_footprint.py"
    module.write_text("", encoding="utf-8")
    (slot / "application.json").write_text(json.dumps({"name": "agent-worktrees"}), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(app_footprint, "__file__", str(module))
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_PLUGIN_STAGED_FROM", raising=False)
    return suite, slot, local / "install-footprint"


def test_app_owns_monitor_registry_and_project_namespaces(copied_slot: tuple[Path, Path, Path]) -> None:
    suite, slot, selector = copied_slot
    selector.write_bytes(b"new\r\n")
    root = slot.parent.parent
    assert config.install_dir() == config.runtime_install_dir() == root
    assert registry_paths.registry_path("projects.yaml") == suite / "registry/projects.yaml"
    assert config.project_dir("sample") == suite / "repos/sample"
    assert status_monitor_runtime._monitor_lock_path() == root / "status-monitor.lock"
    assert status_monitor_cutover.control_token_path() == root / "status-monitor-control.token"
    assert status_monitor_cutover.routing_dir() == root / "status-monitor-routing"
    assert app_footprint.projection_path(root) == root / "state/worktrees-current.sqlite3"
    # Changing user policy governs the next invocation, not the existing owner's shutdown.
    selector.unlink()
    assert status_monitor_cutover.routing_dir() == root / "status-monitor-routing"
    assert not (suite / "repos").exists() and not (root / "state").exists()
    assert not (selector.parent.parent / ".agent-worktrees").exists()


@pytest.mark.parametrize("value", [None, b"legacy\n", b"new\0\n"])
def test_slot_cannot_fall_back_to_legacy_state(copied_slot: tuple[Path, Path, Path], value: bytes | None) -> None:
    _, _, selector = copied_slot
    if value is not None:
        selector.write_bytes(value)
    with pytest.raises(ValueError, match="not enabled|selector"):
        config.install_dir()


def test_slot_refuses_cross_scope_context(copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, selector = copied_slot
    selector.write_bytes(b"new\n")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "other-cell")
    with pytest.raises(ValueError, match="installation context"):
        registry_paths.registry_root()


def test_legacy_or_source_checkout_keeps_its_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path / ".venv"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    assert registry_paths.registry_root(tmp_path / "legacy") == tmp_path / "legacy"


@pytest.mark.parametrize("layout", ["standalone", "legacy", "not-enabled"])
def test_picker_fast_entry_uses_monitor_namespace(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, layout: str,
) -> None:
    from agent_worktrees import picker_fast_entry

    suite, slot, selector = copied_slot
    expected = slot.parent.parent
    if layout == "legacy":
        monkeypatch.setattr(sys, "prefix", str(suite / "legacy-venv"))
        monkeypatch.setenv("AGENT_HOME", str(suite))
        expected = suite / ".agent-worktrees"
    elif layout == "standalone":
        selector.write_bytes(b"new")
    monkeypatch.delenv("WORKTREE_MANAGER_ENGINE_CMD", raising=False)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    requests: list[tuple[Path, str]] = []

    def request(root: Path, project: str) -> None:
        requests.append((root, project))

    monkeypatch.setattr(picker_fast_entry, "_request", request)
    assert picker_fast_entry.dispatch(["--project", "sample"]) is None
    assert requests == ([] if layout == "not-enabled" else [(expected, "sample")])


def test_setup_uses_only_app_scoped_commands_and_receipts(copied_slot: tuple[Path, Path, Path]) -> None:
    from agent_worktrees import application_setup, installer

    suite, slot, selector = copied_slot
    selector.write_bytes(b"new")
    root = slot.parent.parent
    shutil.copyfile(REPO / "libs/installer-engine/runtime_application_binstubs.py",
                    slot / "runtime_application_binstubs.py")
    (suite / "registry").mkdir()
    (suite / "registry/projects.yaml").write_text('{"projects":{}}', encoding="utf-8")
    assert application_setup.setup_application() == 0
    assert installer.local_bin() == root / "bin"
    assert installer._command_arbitration_dir() == root / "state/binstub-receipts"
    assert (root / "bin/agent-worktrees.sh").is_file()
    assert not (selector.parent.parent / ".agent-worktrees").exists()
    assert not (selector.parent.parent / ".local/bin").exists()


@pytest.mark.parametrize("outcome", ["ready", "nonzero", "reselected"])
def test_start_publishes_only_after_healthy_selected_app(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from agent_worktrees import _build_info, _command_binding, runtime_deployment, runtime_monitor_retirements

    _, slot, selector = copied_slot
    selector.write_bytes(b"new\n")
    root = slot.parent.parent
    identity = {"schema": "copilot-extensions.runtime-source", "plugin": "agent-worktrees",
                "package_version": "1.0", "runtime_version": slot.name,
                "source_commit": "a" * 40, "source_tree": "b" * 40, "assembly_hash": "c" * 64}
    monkeypatch.setattr(_build_info, "BUILD_INFO", {
        "version": "1.0", "commit": identity["source_commit"], "branch": "source",
        "source": "source:" + identity["source_commit"], "runtime_version": slot.name,
        "runtime_generation": "d" * 32, "deployment_source": json.dumps(identity),
    })
    monkeypatch.setattr(runtime_deployment, "version", lambda _: "1.0")
    monkeypatch.setattr(_command_binding, "_load_primitive", lambda _: pytest.fail("looked up marketplace"))
    monkeypatch.syspath_prepend(str(REPO / "libs/versioned-runtime"))
    runtime = importlib.import_module("versioned_runtime")
    monkeypatch.setattr(runtime_monitor_retirements, "_runtime", lambda: runtime)
    (slot / "application.json").write_text(json.dumps({
        "name": "agent-worktrees", "construction": {"payload_hash": "e" * 64, "identity": {"runtime_source": identity}},
    }), encoding="utf-8")
    runtime.mark_complete(root, slot.name, payload_hash="e" * 64)
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    manifest = root / "deploy-manifest.json"

    def start() -> int:
        assert not manifest.exists()
        if outcome == "reselected":
            (root / "current-version").write_text("2.0\n", encoding="utf-8")
        return 7 if outcome == "nonzero" else 0

    monkeypatch.setattr(status_monitor_cutover, "start_application", start)
    if outcome == "ready":
        assert runtime_deployment.start_published_application() == 0
        assert json.loads(manifest.read_bytes())["runtime_source"] == identity
    else:
        with pytest.raises(RuntimeError, match="startup failed|selected complete slot"):
            runtime_deployment.start_published_application()
        assert not manifest.exists()
    assert not (selector.parent.parent / ".agent-worktrees").exists()


@pytest.fixture
def legacy_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from agent_worktrees import footprint_guard

    profile = tmp_path / "home"
    monkeypatch.setattr(sys, "prefix", str(profile / ".agent-worktrees" / "versions" / "1.0"))
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    for name in ("COPILOT_EXTENSIONS_CONTEXT", footprint_guard.OVERRIDE):
        monkeypatch.delenv(name, raising=False)
    footprint_guard.stale_legacy.cache_clear()
    yield profile
    footprint_guard.stale_legacy.cache_clear()


def _migrated(profile: Path, *, selector: str = "new", direction: str = "legacy-to-new") -> None:
    suite = profile / ".copilot-extensions"
    (suite / "footprint-migration").mkdir(parents=True)
    (suite / "install-footprint").write_text(f"{selector}\n", encoding="utf-8")
    (suite / "footprint-migration" / "selected.json").write_text(json.dumps({
        "migrationId": "m-1", "direction": direction, "selector": selector, "state": "applied",
    }), encoding="utf-8")


def test_legacy_run_after_a_completed_migration_asks_for_a_restart(
    legacy_slot: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import footprint_guard

    _migrated(legacy_slot)
    with pytest.raises(ValueError, match="restart this session; state moved to the new footprint"):
        app_footprint.current()
    with pytest.raises(SystemExit) as exited:
        footprint_guard.exit_if_stale()
    assert exited.value.code == footprint_guard.EXIT_STALE
    assert "migration m-1" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["no-migration", "rolled-back", "maintenance", "override"])
def test_legacy_run_continues_without_a_completed_forward_migration(
    legacy_slot: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from agent_worktrees import footprint_guard

    if case == "no-migration":
        (legacy_slot / ".copilot-extensions").mkdir(parents=True)
        (legacy_slot / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
    elif case == "rolled-back":
        _migrated(legacy_slot, selector="legacy", direction="new-to-legacy")
    else:
        _migrated(legacy_slot)
        if case == "maintenance":
            (legacy_slot / ".copilot-extensions" / "maintenance").write_text("token\n", encoding="utf-8")
        else:
            monkeypatch.setenv(footprint_guard.OVERRIDE, "1")
    assert app_footprint.current() is None
    footprint_guard.exit_if_stale()
