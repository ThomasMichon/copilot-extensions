"""Read-only owner handover never substitutes an unknown inventory for absence."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import agent_plugin_runtime
from worktree_manager import automatic_updates_legacy as legacy
from worktree_manager.automatic_updates_policy import PolicyError


NativeInventory = tuple[list[tuple[Path, Path]], list[str]]


def _inventory() -> dict[str, Any]:
    return {
        "schema": "copilot-extensions.legacy-update-inventory", "version": 1,
        "ok": True, "adoption_ready": True,
        "automatic_update_capabilities": [
            "self-sweep-automatic-ownership/v1",
            "runtime-repair-automatic-ownership/v1",
            "fleet-registration-automatic-ownership/v1",
        ],
        "legacy_artifacts": [
            {
                "kind": kind, "present": False, "in_flight": False,
                "retirement_required": False, "blocks_adoption": False,
                "inspection_complete": True, "detail": "absent",
            }
            for kind in ("fleet", "self")
        ],
    }


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(
        agent_plugin_runtime, "resolve_installed_plugin_command",
        lambda plugin: ["installed-python", "-m", "agent_machines"],
    )
    monkeypatch.setattr(agent_plugin_runtime, "legacy_plugin_root", lambda plugin: tmp_path / plugin)
    monkeypatch.setattr(legacy, "default_root", lambda: tmp_path, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tmp_path


def test_public_inventory_uses_exact_installed_command(
    installed: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(_inventory()), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    inventory = legacy.installed_inventory()
    assert inventory is not None and inventory["adoption_ready"]
    assert calls[0][0] == [
        "installed-python", "-m", "agent_machines", "fleet-update", "inventory", "--json",
    ]
    assert calls[0][1]["env"]["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"ok": False}, {"adoption_ready": False},
    {"legacy_artifacts": []}, {"legacy_artifacts": [{"kind": []}, {"kind": "self"}]},
])
def test_incomplete_public_inventory_blocks_adoption(
    installed: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps({**_inventory(), **change}), stderr="",
        ),
    )
    with pytest.raises(PolicyError):
        legacy.require_legacy_retired()


@pytest.mark.parametrize("kind,key,value", [
    ("fleet", "present", True), ("fleet", "retirement_required", True),
    ("self", "in_flight", True), ("self", "in_flight", None),
    ("self", "blocks_adoption", True),
    ("self", "inspection_complete", False), ("self", "inspection_complete", None),
])
def test_ready_claim_cannot_override_artifact_evidence(
    installed: Path, monkeypatch: pytest.MonkeyPatch, kind: str, key: str, value: object,
) -> None:
    payload = _inventory()
    next(item for item in payload["legacy_artifacts"] if item["kind"] == kind)[key] = value
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr="",
        ),
    )
    with pytest.raises(PolicyError, match="handover is blocked"):
        legacy.require_legacy_retired()


@pytest.mark.parametrize("capabilities", [
    None, [], ["self-sweep-automatic-ownership/v1"], "all",
])
def test_ready_inventory_from_older_machines_does_not_prove_guarded_maintenance(
    installed: Path, monkeypatch: pytest.MonkeyPatch, capabilities: object,
) -> None:
    payload = {**_inventory(), "automatic_update_capabilities": capabilities}
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr="",
        ),
    )
    with pytest.raises(PolicyError, match="guarded self-sweep, runtime repair or fleet"):
        legacy.require_legacy_retired()


def test_older_installed_cli_is_unavailable_not_absent(
    installed: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
            returncode=2, stdout="", stderr="invalid choice: inventory",
        ),
    )
    with pytest.raises(PolicyError, match="canonical installer"):
        legacy.require_legacy_retired()


def test_corrupt_install_receipt_is_not_optional_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "agent-machines"
    root.mkdir()
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_command", lambda plugin: None)
    monkeypatch.setattr(agent_plugin_runtime, "legacy_plugin_root", lambda plugin: root)
    with pytest.raises(PolicyError, match="inventory runtime is unavailable"):
        legacy.require_legacy_retired()


def test_absent_optional_plugin_still_checks_native_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_command", lambda plugin: None)
    monkeypatch.setattr(agent_plugin_runtime, "legacy_plugin_root", lambda plugin: tmp_path / plugin)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(legacy, "legacy_triggers", lambda: ["owned legacy timer"])
    with pytest.raises(PolicyError, match="retirement"):
        legacy.require_legacy_retired()


def test_orphaned_manual_lock_is_not_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / ".agent-machines" / "self-update" / "sweep.lock.json"
    lock.parent.mkdir(parents=True)
    lock.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_command", lambda plugin: None)
    monkeypatch.setattr(agent_plugin_runtime, "legacy_plugin_root", lambda plugin: tmp_path / plugin)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    with pytest.raises(PolicyError, match="requires verification"):
        legacy.require_legacy_retired()


@pytest.fixture
def native_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> NativeInventory:
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_command", lambda plugin: None)
    monkeypatch.setattr(agent_plugin_runtime, "legacy_plugin_root", lambda plugin: tmp_path / plugin)
    monkeypatch.setattr(legacy, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    calls: list[tuple[Path, Path]] = []
    blockers: list[str] = []

    def observe(home: Path, config: Path) -> list[str]:
        calls.append((home, config))
        return list(blockers)

    monkeypatch.setattr(legacy, "read_linux_absence", observe)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("no raw scheduler command"),
    )
    return calls, blockers


def test_absent_optional_plugin_uses_the_bounded_native_observer(
    native_inventory: NativeInventory, tmp_path: Path,
) -> None:
    calls, _ = native_inventory
    legacy.require_legacy_retired()
    assert calls == [(tmp_path, tmp_path / "config")]


def test_loaded_unit_blocks_without_guessing_inactivity(
    native_inventory: NativeInventory,
) -> None:
    calls, blockers = native_inventory
    blockers.append(f"{legacy.LEGACY_NAME}.timer (loaded; absence is not verified)")
    with pytest.raises(PolicyError, match="retirement"):
        legacy.require_legacy_retired()
    assert len(calls) == 1


@pytest.mark.parametrize("action", ["enable", "enroll"])
def test_absent_units_allow_explicit_enrollment(
    native_inventory: NativeInventory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], action: str,
) -> None:
    from worktree_manager import automatic_updates_autostart as startup
    from worktree_manager import automatic_updates_cli as cli, automatic_updates_process as process
    from worktree_manager import automatic_updates_policy as policy
    from worktree_manager import automatic_updates_support as support

    calls, _ = native_inventory
    monkeypatch.setattr(cli, "require_legacy_root_binding", lambda root: None)
    monkeypatch.setattr(cli, "require_registered_project", lambda name: None)
    monkeypatch.setattr(legacy, "require_engine_admission", lambda project: None)
    monkeypatch.setattr(support, "require_windows_worker", lambda root: None)
    monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "slot")
    activations = []

    def register(root: Path) -> dict[str, bool]:
        assert calls == [(tmp_path, tmp_path / "config")]
        assert policy.load_policy(root).owner == "manager"
        activations.append("startup")
        return {"registered": True}

    def ensure(root: Path) -> dict[str, bool]:
        activations.append("worker")
        return {"running": True}

    monkeypatch.setattr(startup, "register_autostart", register)
    monkeypatch.setattr(process, "ensure_worker", ensure)
    root = tmp_path / "manager"
    flags = ["--harness", "example"] if action == "enroll" else []
    assert cli.main([
        action, *flags, "--project", "example", "--root", str(root), "--apply", "--json",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["policy"]["owner"] == "manager"
    assert result["startup"]["worker_readiness"] == "verified"
    assert activations == ["startup", "worker"]


@pytest.mark.parametrize("retained", [False, True])
def test_unsettled_legacy_inventory_refuses_before_enrollment(
    native_inventory: NativeInventory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], retained: bool,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError
    from worktree_manager import automatic_updates_autostart as startup
    from worktree_manager import automatic_updates_cli as cli, automatic_updates_process as process
    from worktree_manager.automatic_updates_policy import POLICY_NAME

    pending = OwnedCleanupError(None) if retained else PolicyError("account bus unavailable")

    def observe(home: Path, config: Path) -> list[str]:
        raise pending

    monkeypatch.setattr(legacy, "read_linux_absence", observe)
    monkeypatch.setattr(cli, "require_legacy_root_binding", lambda root: None)
    monkeypatch.setattr(cli, "require_registered_project", lambda name: None)
    monkeypatch.setattr(legacy, "require_engine_admission", lambda project: None)
    monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "slot")
    monkeypatch.setattr(
        startup, "register_autostart", lambda root: pytest.fail("unknown absence enrolled startup"),
    )
    monkeypatch.setattr(
        process, "ensure_worker", lambda root: pytest.fail("unknown absence launched a worker"),
    )
    root = tmp_path / "manager"
    arguments = ["enable", "--project", "example", "--root", str(root), "--apply", "--json"]
    if retained:
        with pytest.raises(OwnedCleanupError) as raised:
            cli.main(arguments)
        assert raised.value is pending
    else:
        assert cli.main(arguments) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["state"] == "blocked" and "account bus unavailable" in result["reason"]
    assert not (root / POLICY_NAME).exists()


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_unqualified_fallback_never_probes_another_scheduler(
    native_inventory: NativeInventory, monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    calls, _ = native_inventory
    monkeypatch.setattr(legacy, "sys", SimpleNamespace(platform=platform))
    with pytest.raises(PolicyError, match="qualified installed Machines inventory"):
        legacy.require_legacy_retired()
    assert calls == []


def test_unreadable_optional_runtime_marker_is_not_absence(
    native_inventory: NativeInventory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _ = native_inventory
    marker = tmp_path / "agent-machines" / "current-version"
    original = Path.lstat

    def inspect(path: Path) -> Any:
        if path == marker:
            raise PermissionError("fixture metadata unavailable")
        return original(path)

    monkeypatch.setattr(Path, "lstat", inspect)
    with pytest.raises(PermissionError, match="metadata unavailable"):
        legacy.require_legacy_retired()
    assert calls == []
