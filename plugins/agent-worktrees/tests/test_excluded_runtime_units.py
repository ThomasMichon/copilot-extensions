"""Reconcile obsolete autostart registrations without touching runtime custody."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from agent_worktrees import excluded_runtime_units as units
from agent_worktrees import reconcile, update_runtime, update_runtime_plan
from agent_worktrees.update_gate import MACHINE_GATED_SKIP


_PLUGIN = "agent-codespaces"
_UNIT = "agent-codespaces-owner.service"
_WRAPPER = "/bin/sh bin/codespaces-owner.sh"


class Registration:
    def __init__(
        self, home: Path, plugin: str = _PLUGIN, unit: str = _UNIT, *, app: bool = False,
        start: str | None = None,
    ) -> None:
        self.home = home
        self.plugin = plugin
        self.unit = unit
        base = home / ".copilot-extensions" / "apps" / plugin if app else home / f".{plugin}"
        self.root = base / "engine" if plugin == "agent-index" and unit == "agent-index-engine.service" else base
        self.root.mkdir(parents=True)
        self.python = self.root / "versions" / "1.2.3" / "bin" / "python"
        self.path = home / ".config" / "systemd" / "user" / unit
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.calls: list[tuple[str, ...]] = []
        self.properties = {
            "LoadState": "loaded", "ActiveState": "activating", "SubState": "auto-restart",
            "UnitFileState": "enabled", "FragmentPath": self.path.as_posix(), "DropInPaths": "",
            "NeedDaemonReload": "no", "MainPID": "0", "Result": "exit-code", "ExecMainStatus": "203",
        }
        self.after_disable: Callable[[], None] | None = None
        self.disable_rc = 0
        self.show_rc = 0
        self.show_suffix = ""
        self.write_unit(start or f"{self.python.as_posix()} -I -B -m agent_codespaces owner")

    def write_unit(self, start: str, workdir: Path | None = None) -> None:
        directory = (workdir or self.root).as_posix()
        self.path.write_text(
            f"[Service]\nWorkingDirectory={directory.replace('%', '%%')}/.\nExecStart={start}\n",
            encoding="utf-8",
        )
        self.properties["WorkingDirectory"] = directory + "/."
        self.properties["ExecStart"] = (
            f"{{ path={start.split()[0]} ; argv[]={start} ; ignore_errors=no ; pid=0 ; code=exited ; status=203 }}"
        )

    def systemctl(self, args: Sequence[str]) -> tuple[int, str]:
        self.calls.append(tuple(args))
        if args[0] == "show":
            return self.show_rc, "\n".join(f"{key}={value}" for key, value in self.properties.items()) + self.show_suffix
        if args[0] == "disable" and self.after_disable is not None:
            self.after_disable()
        return (self.disable_rc if args[0] == "disable" else 0), ""

    def inspect(self) -> tuple[units.ExcludedUnitAssessment, ...]:
        return units.inspect_excluded_runtime_units(
            self.plugin, home=self.home, platform_name="linux", systemctl=self.systemctl,
            pid_alive=lambda pid: pid == 4242,
        )

    def retire(self, fingerprint: tuple[int, int, str] | None = None) -> units.ExcludedUnitRetirementResult:
        return units.retire_excluded_runtime_unit(
            self.plugin, self.unit, home=self.home, platform_name="linux", systemctl=self.systemctl,
            pid_alive=lambda pid: pid == 4242, expected_fingerprint=fingerprint,
        )

    def put(self, path: str, data: str = "") -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data, encoding="utf-8")
        return file


def _assert_preserved(reg: Registration, disposition: str, reason: str) -> None:
    before = reg.path.read_bytes()
    assessment, = reg.inspect()
    assert (assessment.disposition, assessment.reason) == (disposition, reason)
    result = reg.retire()
    assert not result.retired and (result.disposition, result.reason) == (disposition, reason)
    assert not any(args[0] == "disable" for args in reg.calls)
    assert reg.path.read_bytes() == before


def test_retire_enabled_orphan_preserves_configuration_and_session_data(tmp_path: Path) -> None:
    reg = Registration(tmp_path)
    configuration = reg.put("config.yaml", "configuration")
    session = reg.put("sessions/session.json", "session data")
    reg.put("running-version.json", '{"pid": 7}')
    assessment, = reg.inspect()
    assert assessment.disposition == "retire-candidate"
    assert assessment.reason == "orphaned-unit-executable-absent"
    assert assessment.runtime_root == reg.root and assessment.fingerprint is not None
    result = reg.retire(assessment.fingerprint)
    assert result.retired and result.disposition == "retired"
    assert reg.calls[1][0] == "show"
    assert reg.calls[2] == ("disable", "--now", reg.unit)
    assert reg.calls[3][0] == "show"
    assert reg.calls[4:] == [("reset-failed", reg.unit), ("daemon-reload",)]
    assert not reg.path.exists() and reg.root.is_dir()
    assert configuration.read_text() == "configuration" and session.read_text() == "session data"


@pytest.mark.parametrize(("plugin", "unit", "command", "target", "app"), [
    (_PLUGIN, _UNIT, _WRAPPER, "bin/codespaces-owner.sh", False),
    (_PLUGIN, _UNIT, _WRAPPER, "bin/codespaces-owner.sh", True),
    ("agent-bridge", "agent-bridge.service", "/bin/bash bin/start-agent-bridge", "bin/start-agent-bridge", False),
    ("agent-index", "agent-index.service", "/bin/bash service.sh", "service.sh", False),
    ("agent-index", "agent-index-engine.service", "/bin/bash engine.sh", "engine.sh", False),
    ("agent-index", "agent-index-engine.service", "/bin/bash engine.sh", "engine.sh", True),
])
def test_wrappers_without_slots_are_obsolete(
    tmp_path: Path, plugin: str, unit: str, command: str, target: str, app: bool,
) -> None:
    reg = Registration(tmp_path, plugin, unit, start=command, app=app)
    missing, = reg.inspect()
    assert missing.reason == "orphaned-unit-wrapper-absent"
    script = reg.put(target, "wrapper")
    obsolete, = reg.inspect()
    assert obsolete.disposition == "retire-candidate" and obsolete.reason == "orphaned-unit-runtime-absent"
    assert reg.retire().retired and script.exists()


@pytest.mark.parametrize(("plugin", "unit", "command", "app"), [
    ("agent-dispatch", "agent-dispatch.service",
     '/usr/bin/env AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch /bin/bash {root}/bin/runtime-gate.sh serve', False),
    ("agent-dispatch", "agent-dispatch-supervisor.service", "{root}/supervise-service.sh --systemd-unit {unit}", False),
    ("agent-dispatch", "agent-dispatch-supervisor-scheduler.service", "{root}/supervise-service.sh --systemd-unit {unit}", False),
    ("agent-vault", "agent-vault.service",
     "/bin/sh {root}/bin/vault-service.sh {python} {root} --foreground --persistent --handoff-stdin "
     "--configuration-root {root} --native-default-owner", False),
    ("agent-vault", "agent-vault-a1b2c3d4e5f6.service",
     "/bin/sh {root}/bin/vault-service.sh {python} {root} --foreground --persistent --handoff-stdin "
     "--configuration-root {root} --native-default-owner", True),
])
def test_direct_installer_forms_are_attributed(
    tmp_path: Path, plugin: str, unit: str, command: str, app: bool,
) -> None:
    reg = Registration(tmp_path, plugin, unit, app=app)
    reg.write_unit(command.format(root=reg.root.as_posix(), unit=unit, python=reg.python.as_posix()))
    if plugin == "agent-vault":
        # Keeping vault-service.sh present while its pinned versioned Python slot is absent must still retire.
        reg.put("bin/vault-service.sh", "#!/bin/sh\n")
    elif plugin == "agent-dispatch":
        # Retained launcher scripts without any runtime Python slot must still be classified as obsolete.
        reg.put("bin/runtime-gate.sh" if unit == "agent-dispatch.service" else "supervise-service.sh", "#!/bin/bash\n")
    assessment, = reg.inspect()
    assert assessment.disposition == "retire-candidate"
    assert reg.retire().retired


@pytest.mark.parametrize(("unit", "command", "launcher"), [
    ("agent-dispatch.service",
     "/usr/bin/env AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch /bin/bash {root}/bin/runtime-gate.sh serve",
     "bin/runtime-gate.sh"),
    ("agent-dispatch-supervisor.service", "{root}/supervise-service.sh --systemd-unit {unit}", "supervise-service.sh"),
])
def test_dispatch_launcher_preserves_when_slot_exists(
    tmp_path: Path, unit: str, command: str, launcher: str,
) -> None:
    reg = Registration(tmp_path, "agent-dispatch", unit)
    reg.write_unit(command.format(root=reg.root.as_posix(), unit=unit))
    reg.put(launcher, "#!/bin/bash\n")
    reg.put("versions/1.2.3/bin/python", "")
    _assert_preserved(reg, "preserved-active-root", "unit-runtime-slot-present")


@pytest.mark.parametrize("mode", ["slot-present", "live-process", "no-slot"])
def test_legacy_wrapper_checks_effective_new_footprint_runtime(tmp_path: Path, mode: str) -> None:
    reg = Registration(tmp_path, start=_WRAPPER)
    reg.properties.update(ActiveState="inactive", SubState="dead")
    reg.put("bin/codespaces-owner.sh", "#!/bin/sh\n")
    suite = tmp_path / ".copilot-extensions"
    app_root = suite / "apps" / _PLUGIN
    app_root.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    (app_root / "current-version").write_text("2.0.0\n", encoding="utf-8")
    if mode == "slot-present":
        python = app_root / "versions" / "2.0.0" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("", encoding="utf-8")
        _assert_preserved(reg, "preserved-active-root", "unit-runtime-slot-present")
    elif mode == "live-process":
        (app_root / "running-version.json").write_text('{"pid": 4242}', encoding="utf-8")
        _assert_preserved(reg, "preserved-serving", "live-runtime-process")
    else:
        assessment, = reg.inspect()
        assert assessment.disposition == "retire-candidate" and assessment.reason == "orphaned-unit-runtime-absent"
        assert reg.retire().retired


@pytest.mark.parametrize("recovery", ["executable-restored", "unit-activated"])
def test_refuse_unlink_when_runtime_recovers_during_disable(tmp_path: Path, recovery: str) -> None:
    reg = Registration(tmp_path)
    assessment, = reg.inspect()
    assert assessment.fingerprint is not None

    def recover() -> None:
        if recovery == "executable-restored":
            reg.put("versions/1.2.3/bin/python", "")
        else:
            reg.properties.update(ActiveState="active", SubState="running", MainPID="4242")

    reg.after_disable = recover
    result = reg.retire(assessment.fingerprint)
    assert not result.retired and reg.path.exists()
    if recovery == "executable-restored":
        assert (result.disposition, result.reason) == ("preserved-active-root", "unit-executable-present")
    else:
        assert (result.disposition, result.reason) == ("preserved-serving", "unit-active")


def test_refuse_retirement_when_install_lock_is_held(tmp_path: Path) -> None:
    reg = Registration(tmp_path)
    assessment, = reg.inspect()
    with units._hold_install_lock(reg.root) as lock_state:
        assert lock_state == "ok"
        result = reg.retire(assessment.fingerprint)
    assert not result.retired and reg.path.exists()
    assert (result.disposition, result.reason) == ("refused-ambiguous", "active-install-lock")
    assert not any(args[0] == "disable" for args in reg.calls)


def test_refuse_dispatch_and_index_engine_producer_locks(tmp_path: Path) -> None:
    dispatch = Registration(
        tmp_path, "agent-dispatch", "agent-dispatch.service",
        start=f"/usr/bin/env AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch /bin/bash {(tmp_path / '.agent-dispatch').as_posix()}/bin/runtime-gate.sh serve",
    )
    assessment, = dispatch.inspect()
    with units._hold_install_lock(dispatch.root, ".activate.lock") as state:
        assert state == "ok"
        blocked = dispatch.retire(assessment.fingerprint)
    assert not blocked.retired and (blocked.disposition, blocked.reason) == ("refused-ambiguous", "active-install-lock")
    assert not any(args[0] == "disable" for args in dispatch.calls)

    # Also honor Dispatch's symlink-fallback .activate.lock.pid when owner PID is live (or non-symlink).
    (dispatch.root / ".activate.lock.pid").write_text("4242", encoding="utf-8")
    pid_blocked = dispatch.retire(assessment.fingerprint)
    assert not pid_blocked.retired and (pid_blocked.disposition, pid_blocked.reason) == ("refused-ambiguous", "active-install-lock")
    (dispatch.root / ".activate.lock.pid").unlink()

    engine = Registration(tmp_path, "agent-index", "agent-index-engine.service", start="/bin/bash engine.sh")
    engine_assessment, = engine.inspect()
    with units._hold_install_lock(tmp_path / ".agent-index", ".install.lock") as state:
        assert state == "ok"
        engine_blocked = engine.retire(engine_assessment.fingerprint)
    assert not engine_blocked.retired and (engine_blocked.disposition, engine_blocked.reason) == ("refused-ambiguous", "active-install-lock")
    assert not any(args[0] == "disable" for args in engine.calls)


def test_refuse_vault_pid_receipt_lock_and_hold_during_disable(tmp_path: Path) -> None:
    root = (tmp_path / ".agent-vault").as_posix()
    vault = Registration(
        tmp_path, "agent-vault", "agent-vault.service",
        start=f"/bin/sh {root}/bin/vault-service.sh {root}/versions/1.2.3/bin/python {root} --foreground --persistent --handoff-stdin",
    )
    assessment, = vault.inspect()
    pid_receipt = vault.root / ".install.lock.pid"
    pid_receipt.write_text("copilot-extensions.install-lock-pid:v1:4242\n", encoding="utf-8")
    blocked = vault.retire(assessment.fingerprint)
    assert not blocked.retired and (blocked.disposition, blocked.reason) == ("refused-ambiguous", "active-install-lock")
    assert not any(args[0] == "disable" for args in vault.calls)
    pid_receipt.unlink()

    reap_mutex = vault.root / ".install.lock.pid.reap"
    reap_mutex.write_text("copilot-extensions.install-lock-pid:v1:4242\n", encoding="utf-8")
    reap_blocked = vault.retire(assessment.fingerprint)
    assert not reap_blocked.retired and (reap_blocked.disposition, reap_blocked.reason) == ("refused-ambiguous", "active-install-lock")
    reap_mutex.unlink()

    seen_receipt: list[str] = []
    vault.after_disable = lambda: seen_receipt.append(pid_receipt.read_text(encoding="utf-8"))
    retired = vault.retire(assessment.fingerprint)
    assert retired.retired
    assert seen_receipt == [f"copilot-extensions.install-lock-pid:v1:{os.getpid()}\n"]
    assert not pid_receipt.exists()


def test_retire_inspects_only_target_unit_not_siblings(tmp_path: Path) -> None:
    primary = Registration(
        tmp_path, "agent-dispatch", "agent-dispatch.service",
        start=f"/usr/bin/env AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch /bin/bash {(tmp_path / '.agent-dispatch').as_posix()}/bin/runtime-gate.sh serve",
    )
    for sibling in ("agent-dispatch-supervisor.service", "agent-dispatch-supervisor-alpha.service"):
        (primary.path.parent / sibling).write_text("[Service]\nWorkingDirectory=/tmp\nExecStart=/bin/true\n", encoding="utf-8")
    shown: list[str] = []

    def tracking_systemctl(args: Sequence[str]) -> tuple[int, str]:
        if args[0] == "show":
            shown.append(args[-1])
        return primary.systemctl(args)

    result = units.retire_excluded_runtime_unit(
        "agent-dispatch", "agent-dispatch.service", home=tmp_path,
        platform_name="linux", systemctl=tracking_systemctl, pid_alive=lambda _pid: False,
    )
    assert result.retired and shown == ["agent-dispatch.service", "agent-dispatch.service"]


@pytest.mark.parametrize(("file", "content", "disposition", "reason"), [
    ("running-version.json", '{"pid": 4242}', "preserved-serving", "live-runtime-process"),
    ("owner.pid", "4242\n", "preserved-serving", "live-runtime-process"),
    ("run/agent-vault-service.pid", "4242\n", "preserved-serving", "live-runtime-process"),
    ("leases/retained.json", "", "preserved-serving", "active-runtime-leases"),
    ("connection-owner.live.json", "{}", "preserved-serving", "active-connection-owner-state"),
    ("sockets/socket-info", "", "preserved-serving", "active-transport-state"),
    ("dev-claim.json", "{}", "preserved-active-root", "active-dev-claim"),
    ("runtime-deployment.json", "{}", "refused-ambiguous", "managed-or-cell-ownership"),
    ("running-version.json", "{}", "refused-ambiguous", "invalid-runtime-pid"),
])
def test_preserve_runtime_custody(tmp_path: Path, file: str, content: str, disposition: str, reason: str) -> None:
    plugin = "agent-vault" if file == "run/agent-vault-service.pid" else _PLUGIN
    unit = "agent-vault.service" if plugin == "agent-vault" else _UNIT
    start = None
    if plugin == "agent-vault":
        root = (tmp_path / ".agent-vault").as_posix()
        start = f"/bin/sh {root}/bin/vault-service.sh {root}/versions/1.2.3/bin/python {root} --foreground --persistent --handoff-stdin"
    reg = Registration(tmp_path, plugin, unit, start=start)
    marker = reg.put(file, content)
    _assert_preserved(reg, disposition, reason)
    assert marker.exists()


@pytest.mark.parametrize("foreign_directory", [True, False])
def test_preserve_same_name_user_unit(tmp_path: Path, foreign_directory: bool) -> None:
    reg = Registration(tmp_path)
    reg.write_unit("/usr/bin/sleep infinity", workdir=tmp_path if foreign_directory else None)
    reason = "foreign-working-directory" if foreign_directory else "foreign-exec-start"
    _assert_preserved(reg, "preserved-user-owned", reason)


@pytest.mark.parametrize(("property_values", "reason"), [
    ({"ActiveState": "active", "SubState": "running", "MainPID": "4242"}, "unit-active"),
    ({"ActiveState": "activating", "SubState": "start"}, "unit-active"),
    ({"ActiveState": "failed", "SubState": "failed", "MainPID": "4242"}, "unit-main-pid-present"),
])
def test_preserve_live_manager_state(tmp_path: Path, property_values: dict[str, str], reason: str) -> None:
    reg = Registration(tmp_path)
    reg.properties.update(property_values)
    _assert_preserved(reg, "preserved-serving", reason)


@pytest.mark.parametrize("target", ["direct", "current-version", "last-known-good", "fallback"])
def test_preserve_existing_executables(tmp_path: Path, target: str) -> None:
    reg = Registration(tmp_path)
    reg.properties.update(ActiveState="inactive", SubState="dead")
    reg.put("versions/1.2.3/bin/python")
    if target != "direct":
        reg.write_unit(_WRAPPER)
        reg.put("bin/codespaces-owner.sh")
        if target != "fallback":
            reg.put(target, "1.2.3\n")
    reason = "unit-executable-present" if target == "direct" else "unit-runtime-slot-present"
    _assert_preserved(reg, "preserved-active-root", reason)


@pytest.mark.parametrize(("key", "value", "reason"), [
    ("DropInPaths", "/state/custom.conf", "drop-in-overrides-present"),
    ("NeedDaemonReload", "yes", "pending-daemon-reload"),
    ("FragmentPath", "/other/owner.service", "effective-unit-mismatch"),
    ("WorkingDirectory", "/other/runtime", "effective-unit-mismatch"),
    ("ExecStart", "{ path=/bin/sh ; argv[]=/bin/sh bin/codespaces-owner.sh ; ignore_errors=no ; }",
     "effective-exec-start-mismatch"),
    ("MainPID", "unknown", "invalid-runtime-pid"),
])
def test_refuse_ambiguous_manager_settings(tmp_path: Path, key: str, value: str, reason: str) -> None:
    reg = Registration(tmp_path)
    reg.properties[key] = value
    _assert_preserved(reg, "refused-ambiguous", reason)


@pytest.mark.parametrize("dropin_dir", [f"{_UNIT}.d", "service.d"])
def test_refuse_on_disk_dropin_directory_even_before_reload(tmp_path: Path, dropin_dir: str) -> None:
    reg = Registration(tmp_path)
    override = reg.path.parent / dropin_dir / "override.conf"
    override.parent.mkdir(parents=True)
    override.write_text("[Service]\nExecStart=\nExecStart=/usr/bin/custom\n", encoding="utf-8")
    _assert_preserved(reg, "refused-ambiguous", "drop-in-overrides-present")


@pytest.mark.parametrize("indirect", ["unit", "unit-directory", "runtime-root"])
def test_refuse_indirect_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indirect: str) -> None:
    reg = Registration(tmp_path)
    path = {"unit": reg.path, "unit-directory": reg.path.parent.parent, "runtime-root": reg.root}[indirect]
    original = units._lstat

    def fake_symlink(candidate: Path) -> os.stat_result | None:
        info = original(candidate)
        if candidate == path and info is not None:
            return os.stat_result((stat.S_IFLNK, *tuple(info)[1:]))
        return info

    monkeypatch.setattr(units, "_lstat", fake_symlink)
    reason = "unit-not-ordinary-file" if indirect == "unit" else "indirect-path"
    _assert_preserved(reg, "refused-ambiguous", reason)


@pytest.mark.parametrize("case", ["error", "duplicate", "unknown", "missing"])
def test_refuse_unverified_manager_response(tmp_path: Path, case: str) -> None:
    reg = Registration(tmp_path)
    reason = "invalid-manager-properties"
    if case == "error":
        reg.show_rc = 1
        reason = "systemctl-show-failed"
    elif case == "missing":
        del reg.properties["Result"]
    else:
        reg.show_suffix = "\nMainPID=0" if case == "duplicate" else "\nUnknownProperty=value"
    _assert_preserved(reg, "refused-ambiguous", reason)


@pytest.mark.parametrize("mutation", ["before-disable", "during-disable", "disable-failed"])
def test_revalidate_unit_and_never_unlink_after_failed_disable(tmp_path: Path, mutation: str) -> None:
    reg = Registration(tmp_path)
    assessment, = reg.inspect()
    assert assessment.fingerprint is not None

    def change() -> None:
        reg.path.write_bytes(reg.path.read_bytes() + b"# unit changed\n")

    if mutation == "before-disable":
        change()
    elif mutation == "during-disable":
        reg.after_disable = change
    else:
        reg.disable_rc = 1
    result = reg.retire(assessment.fingerprint)
    assert not result.retired and result.disposition == "refused-ambiguous" and reg.path.exists()
    assert result.reason == ("disable-failed" if mutation == "disable-failed" else "unit-changed")
    assert any(args[0] == "disable" for args in reg.calls) is (mutation != "before-disable")
    assert not any(args[0] == "daemon-reload" for args in reg.calls)


def _patch_lifecycle(reg: Registration, monkeypatch: pytest.MonkeyPatch) -> Path:
    payload = reg.home / "payload"
    payload.mkdir()
    (payload / "plugin.json").write_text('{"runtimeScope": "machine-gated"}', encoding="utf-8")
    monkeypatch.setattr(reconcile, "_home", lambda: reg.home)
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda _name: payload)
    monkeypatch.setattr(reconcile, "read_enabled_plugins", lambda _repo: [reg.plugin])
    monkeypatch.setattr(reconcile, "load_runtime_gate", lambda _repo: {reg.plugin: {"other"}})
    monkeypatch.setattr(reconcile, "gate_manifest_present", lambda _repo: True)
    monkeypatch.setattr(reconcile, "load_cache", dict)
    monkeypatch.setattr(reconcile, "save_cache", lambda _cache: None)
    monkeypatch.setattr("agent_worktrees.machine_identity.repository_config", lambda _repo: None)
    monkeypatch.setattr("agent_worktrees.machine_identity.runtime_policy_physical_machine", lambda *_args, **_kw: "local")
    monkeypatch.setattr(update_runtime_plan, "_machine_gate_blocks", lambda *_args: True)
    monkeypatch.setattr(update_runtime_plan, "_resolve_non_override_payload_dir", lambda *_args: (False, payload))
    monkeypatch.setattr(units, "_systemctl", reg.systemctl)
    inspect = units.inspect_excluded_runtime_units

    def linux_inspect(
        name: str, *, home: Path, systemctl: Callable[[Sequence[str]], tuple[int, str]] | None = None,
        platform_name: str | None = None, pid_alive: Callable[[object], bool] | None = None,
        unit: str | None = None,
    ) -> tuple[units.ExcludedUnitAssessment, ...]:
        return inspect(
            name, home=home, platform_name=platform_name or "linux",
            systemctl=systemctl, pid_alive=pid_alive, unit=unit,
        )

    monkeypatch.setattr(units, "inspect_excluded_runtime_units", linux_inspect)
    return payload


@pytest.mark.parametrize("state", ["orphan", "user", "serving", "ambiguous", "disabled"])
def test_reconcile_plan_and_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    reg = Registration(tmp_path)
    _patch_lifecycle(reg, monkeypatch)
    if state == "user":
        reg.write_unit("/usr/bin/sleep infinity")
    elif state == "serving":
        reg.properties.update(ActiveState="active", SubState="running", MainPID="4242")
    elif state == "ambiguous":
        reg.properties["DropInPaths"] = "/state/custom.conf"
    elif state == "disabled":
        reg.properties.update(UnitFileState="disabled", ActiveState="inactive", SubState="dead")
    plan = reconcile.build_plan(tmp_path, machine="local", save=False)
    logs: list[str] = []
    if state == "orphan":
        update, = plan["updates"]
        assert update["phase"] == "runtime-retirement" and update["unit"] == reg.unit
        custom_commands: list[Sequence[str]] = []
        def custom_runner(argv: Sequence[str]) -> int:
            custom_commands.append(argv)
            return 0

        assert reconcile.apply_plan(tmp_path, machine="local", passes=1, runner=custom_runner)["executed"][0]["ok"]
        assert custom_commands == [update["argv"]] and reg.path.exists()
        execution, = reconcile.apply_plan(tmp_path, machine="local", log=logs.append)["executed"]
        assert execution["ok"] and execution["disposition"] == "retired" and not reg.path.exists()
        assert "[retired]" in "\n".join(logs)
    else:
        assert plan["action"] == "continue"
        summary = reconcile.apply_plan(tmp_path, machine="local", log=logs.append)
        assert not summary["executed"]
        if state in {"user", "serving"}:
            expected = "preserved-user-owned" if state == "user" else "preserved-serving"
            assert "diagnostics" not in plan and "diagnostics" not in summary
            disposition, = plan["excluded_unit_dispositions"]
            assert disposition["disposition"] == expected
            assert summary["excluded_unit_dispositions"][0]["disposition"] == expected
            assert expected in "\n".join(logs)
        elif state == "ambiguous":
            diagnostic, = plan["diagnostics"]
            assert diagnostic["reason"] == "refused-ambiguous"
            assert summary["diagnostics"][0]["reason"] == "refused-ambiguous"
        else:
            assert "diagnostics" not in plan and "excluded_unit_dispositions" not in plan
        assert reg.path.exists()


@pytest.mark.parametrize("planner", ["registered", "module"])
@pytest.mark.parametrize("state", ["orphan", "user", "serving", "disabled", "non-linux", "disable-fails"])
def test_update_planner_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planner: str, state: str,
) -> None:
    reg = Registration(tmp_path)
    payload = _patch_lifecycle(reg, monkeypatch)
    if state == "user":
        reg.write_unit("/usr/bin/sleep infinity")
    elif state == "serving":
        reg.properties.update(ActiveState="active", SubState="running", MainPID="4242")
    elif state == "disabled":
        reg.properties.update(UnitFileState="disabled", ActiveState="inactive", SubState="dead")
    elif state == "disable-fails":
        reg.disable_rc = 1
    platform_name = "win32" if state == "non-linux" else "linux"
    step = (
        update_runtime_plan.plan_registered(reg.plugin, platform_name, force=True)
        if planner == "registered"
        else update_runtime_plan.plan_module(reg.plugin, payload, platform_name, force=True)
    )
    assert not step.eligible
    status = update_runtime._execute_runtime_step(step)
    if state in {"orphan", "disable-fails"}:
        assert step.phase == "runtime_retirement" and step.retire_units == (reg.unit,)
        if state == "orphan":
            assert status.startswith("OK (excluded runtime; retired obsolete unit(s): ")
            assert not reg.path.exists()
        else:
            assert status.startswith("FAILED") and "disable-failed" in status and reg.path.exists()
    else:
        assert step.retire_units == () and reg.path.exists()
        assert not any(args[0] == "disable" for args in reg.calls)
        if state == "user":
            assert "preserved-user-owned" in status
        elif state == "serving":
            assert "preserved-serving" in status
        else:
            assert status == MACHINE_GATED_SKIP
        if state == "non-linux":
            assert reg.calls == []
