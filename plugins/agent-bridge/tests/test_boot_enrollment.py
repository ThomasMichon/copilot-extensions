from __future__ import annotations

import json
import runpy
import shutil
import subprocess
import sys
from argparse import Namespace
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from agent_bridge import boot_enrollment as boot
from agent_bridge import service_process_cli
from agent_bridge.install_paths import systemd_unit_name
from agent_procutil._short_runtime_slot import short_runtime_name

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux user systemd enrollment")


@dataclass
class Manager:
    path: Path
    root: Path
    calls: list[tuple[str, ...]] = field(default_factory=list)
    legacy_state: str = "disabled"
    enabled: bool = False

    def native(self, *args: str) -> str:
        self.calls.append(args)
        if args[2] == "show":
            legacy = args[-1] == "agent-bridge.service"
            loaded = legacy or self.path.exists()
            unit_state = "enabled" if self.enabled else "disabled"
            if legacy:
                unit_state = self.legacy_state
            return (
                f"LoadState={'loaded' if loaded else 'not-found'}\n"
                f"UnitFileState={unit_state}\n"
                f"FragmentPath={self.path if loaded else ''}\nDropInPaths=\n"
                f"WorkingDirectory={str(self.root) if loaded else ''}\n"
            )
        if args[2] == "enable":
            link = self.path.parent / "default.target.wants" / self.path.name
            link.parent.mkdir(exist_ok=True)
            link.symlink_to(self.path)
            self.enabled = True
        elif args[0] == "systemd-analyze":
            assert args[2] == "verify" and Path(args[-1]).is_file()
        else:
            assert args[2] == "daemon-reload"
        return ""


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Manager:
    root = tmp_path / "Application % Data/apps/agent-bridge"
    path = tmp_path / ".config/systemd/user" / systemd_unit_name(root)
    instance = Manager(path, root)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(boot, "_check_path", lambda path: None)
    monkeypatch.setattr(
        boot, "_selected_launcher", lambda home: (root, home / ".local/bin/agent-bridge"),
    )
    monkeypatch.setattr(boot, "_native", instance.native)
    return instance


def test_preview_is_read_only_and_enrollment_never_activates_a_service(manager: Manager) -> None:
    body = boot.enroll(dry_run=True)
    assert "WorkingDirectory=" + str(manager.root).replace("%", "%%") + "/." in body
    assert "KillMode=process\n" in body
    assert not manager.path.parent.exists()
    assert all(call[2] == "show" for call in manager.calls)
    manager.calls.clear()
    assert "no daemon restart" in boot.enroll(dry_run=False)
    assert manager.path.read_text() == body
    assert manager.enabled
    assert {call[2] for call in manager.calls} == {"show", "verify", "daemon-reload", "enable"}
    assert [call[-1] for call in manager.calls if call[2] == "enable"] == [manager.path.name]


def test_refuses_enablement_if_selection_changes_during_reload(
    manager: Manager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def native(*args: str) -> str:
        result = manager.native(*args)
        if args[2] == "daemon-reload":
            monkeypatch.setattr(boot, "_selected_launcher", lambda home: (home, home / ".local/bin/agent-bridge"))
        return result

    monkeypatch.setattr(boot, "_native", native)
    with pytest.raises(ValueError, match="publication changed before enablement"):
        boot.enroll(dry_run=False)
    assert not manager.enabled and all(call[2] != "enable" for call in manager.calls)


@pytest.mark.parametrize("legacy_enabled", [False, True])
def test_foreign_or_conflicting_registration_is_not_modified(
    manager: Manager, legacy_enabled: bool,
) -> None:
    if legacy_enabled:
        manager.legacy_state = "enabled"
    else:
        manager.path.parent.mkdir(parents=True)
        manager.path.write_text("[Service]\nExecStart=/bin/true\n")
        manager.path.chmod(0o644)
    message = "Disable the legacy" if legacy_enabled else "not the owned"
    with pytest.raises(ValueError, match=message):
        boot.enroll(dry_run=False)
    assert all(call[2] == "show" for call in manager.calls)
    if not legacy_enabled:
        assert manager.path.read_text() == "[Service]\nExecStart=/bin/true\n"


@pytest.mark.parametrize("short", [False, True])
def test_only_the_selected_application_publication_can_be_used_at_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short: bool,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps/agent-bridge"
    version = "1.2+fixture"
    slot = root / "versions" / (short_runtime_name(version) if short else version)
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n")
    (root / "current-version").write_text(f"{version}\n")
    (slot / "application.json").write_text(json.dumps({
        "name": "agent-bridge", "commands": ["agent-bridge"],
        "root_environment": "AGENT_BRIDGE_INSTALL_DIR", "default_directory": ".agent-bridge",
    }))
    repo = Path(__file__).resolve().parents[3]
    renderer = slot / "runtime_application_binstubs.py"
    shutil.copyfile(repo / "libs/installer-engine/runtime_application_binstubs.py", renderer)
    retained = slot / ".runtime-bootstrap"
    shutil.copytree(repo / "libs/versioned-runtime", retained, ignore=shutil.ignore_patterns("__pycache__"))
    (retained / "versioned_runtime.py").chmod(0o644)
    marker = slot / ".install-complete.json"
    marker.write_text(json.dumps({"version": version, "completed_at": "fixture", "pid": 1}))
    python = prefix / "bin/python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\nexit 1\n")
    python.chmod(0o700)
    for path in (
        suite / "install-footprint", root / "current-version", slot / "application.json", renderer,
    ):
        path.chmod(0o644)
    launcher = tmp_path / ".local/bin/agent-bridge"
    launcher.parent.mkdir(parents=True)
    renderer_function = runpy.run_path(str(renderer))["global_binstubs"]
    selector = {}
    if short:
        receipt = slot / ".runtime-slot-ownership.json"
        receipt.write_text(json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
            "runtime": {"version": version, "root": str(slot)},
        }))
        helper = slot / ".runtime-bootstrap/_short_runtime_slot.py"
        shutil.copyfile(repo / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py", helper)
        helper.chmod(0o644)
        bootstrap = Path(sys.executable).resolve(strict=True)
        monkeypatch.setattr(sys, "_base_executable", str(bootstrap), raising=False)
        selector["short_selector"] = (bootstrap, helper.read_text())
    publication = renderer_function(
        "agent-bridge", "AGENT_BRIDGE_INSTALL_DIR", ".agent-bridge", root=root, **selector,
    )
    launcher.write_text(publication["agent-bridge"])
    launcher.chmod(0o700)
    short_helper = launcher.with_name("agent-bridge-select-slot.py")
    if short:
        short_helper.write_text(publication[short_helper.name])
        short_helper.chmod(0o644)
    module = prefix / "site-packages/agent_bridge/boot_enrollment.py"
    monkeypatch.setattr(boot, "__file__", str(module))
    monkeypatch.setattr(sys, "prefix", str(prefix))
    check_path = boot._check_path
    monkeypatch.setattr(boot, "_check_path", lambda path: None)
    monkeypatch.setattr(boot, "effective_config_dir", lambda: root)
    with pytest.raises(ValueError, match="executable selected Bridge command"):
        boot._selected_launcher(tmp_path)
    entry = slot / "agent-bridge.sh"
    entry.write_text("#!/bin/sh\nexit 1\n")
    entry.chmod(0o600)
    with pytest.raises(ValueError, match="executable selected Bridge command"):
        boot._selected_launcher(tmp_path)
    entry.chmod(0o700)
    assert boot._selected_launcher(tmp_path) == (root, launcher)
    if short:
        original = python.rename(python.with_name("python-fixture"))
        python.mkdir(mode=0o700)
        with pytest.raises(ValueError, match="owned executable selected interpreter"):
            boot._selected_launcher(tmp_path)
        python.rmdir()
        python.symlink_to(original)
        with pytest.raises(ValueError, match="owned executable selected interpreter"):
            boot._selected_launcher(tmp_path)
        python.unlink()
        original.rename(python)
        assert boot._selected_launcher(tmp_path) == (root, launcher)
    marker.write_text(json.dumps({"version": "stale", "completed_at": "fixture", "pid": 1}))
    with pytest.raises(ValueError, match="complete current generation"):
        boot._selected_launcher(tmp_path)
    marker.write_text(json.dumps({"version": version, "completed_at": "fixture", "pid": 1}))
    changed = short_helper if short else launcher
    changed.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(ValueError, match="not the selected application publication"):
        boot._selected_launcher(tmp_path)
    changed.write_text(publication[changed.name])
    launcher.parent.chmod(0o775)
    monkeypatch.setattr(boot, "_check_path", lambda path: check_path(path) if path == launcher.parent else None)
    with pytest.raises(ValueError, match="writable by other users"):
        boot._selected_launcher(tmp_path)


def test_cli_reports_native_timeout_as_an_enrollment_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def stalled(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired("systemctl", 30)

    monkeypatch.setattr(boot, "run_caller_owned", stalled)
    monkeypatch.setattr(boot, "enroll", lambda **_kw: boot._native("systemctl", "--user", "show"))
    with pytest.raises(SystemExit) as caught:
        service_process_cli._cmd_service(Namespace(service_action="enroll-boot", dry_run=True))
    assert caught.value.code == 1
    assert "Bridge boot enrollment refused: systemctl --user show exceeded its 30-second deadline" in capsys.readouterr().err
