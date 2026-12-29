from __future__ import annotations

import ast
import json
import hashlib
from collections.abc import Sequence
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from typing import Any

import pytest
from agent_procutil import _short_runtime_slot

from worktree_manager import footprint_convergence as convergence
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration_state as states
from worktree_manager import footprint_migration_registration_backends as backends
from worktree_manager import footprint_migration_registrations as registrations
from worktree_manager import footprint_posix_autostart as autostart
from worktree_manager import promoted_footprint
from worktree_manager.footprint_migration_processes import ProcessInfo


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _marketplace(market: Path) -> None:
    _write(market / ".github/plugin/marketplace.json", json.dumps({
        "name": "copilot-extensions", "plugins": [{"name": "example", "source": "plugins/example"}],
    }))
    _write(market / "plugins/example/plugin.json", '{"name":"example"}')


def _file_inventory(root: Path) -> dict[Path, bytes | None]:
    return {path.relative_to(root): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}


def test_plan_distinguishes_launcher_marketplace_and_runtime_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    copilot = tmp_path / ".copilot"
    checkout = tmp_path / "checkout"
    footprint = suite / "local-promoted-footprint"
    market = footprint / "marketplace"
    _marketplace(market)
    (footprint / "apps/worktree-manager").mkdir(parents=True)
    (footprint / "wheels").mkdir()
    _write(footprint / "promoted-footprint.json", json.dumps({
        "schema": "copilot-extensions.promoted-footprint", "version": 1, "kind": "local-promotion",
        "source_commit": "a" * 40, "source_tree": "b" * 40,
        "apps": ["worktree-manager"], "wheels_dir": "wheels", "marketplace_dir": "marketplace",
    }))
    _write(suite / "promoted-footprint-override.json", json.dumps({
        "schema": "copilot-extensions.promoted-footprint-override",
        "version": 1, "path": str(footprint),
    }))
    _write(copilot / "settings.json", "// user settings\n\n" + json.dumps({
        "extraKnownMarketplaces": {
            "copilot-extensions": {"source": {"source": "git", "url": "https://example.com/private"}},
        },
    }))
    _write(checkout / ".github/copilot/settings.local.json", json.dumps({
        "extraKnownMarketplaces": {
            "copilot-extensions": {"source": {"source": "directory", "path": str(market)}},
        },
    }))
    _write(suite / "install-footprint", "new\n")
    cache = copilot / "installed-plugins/copilot-extensions"
    door = _write(tmp_path / ".local/bin/agent-bridge", f'exec "{cache}/agent-bridge/bin/run" "$@"')
    win_door = _write(tmp_path / ".local/bin/agent-bridge.cmd", (
        r'@"%USERPROFILE%\.copilot\installed-plugins\copilot-extensions\agent-bridge\bin\run.cmd"'
    ))
    app = suite / "apps/agent-dispatch"
    global_bin = tmp_path / ".local/bin"
    canonical = Path(__file__).resolve().parents[2] / "libs/installer-engine/runtime_application_binstubs.py"
    renderer = runpy.run_path(str(canonical))["global_binstubs"]
    for command in ("agent-dispatch", "agent-dispatch-admin"):
        for name, script in renderer(command, "AGENT_DISPATCH_HOME", ".agent-dispatch", root=app).items():
            _write(global_bin / name, script)
    clean_door = global_bin / "agent-dispatch"
    shadow = _write(tmp_path / "earlier-bin/agent-dispatch-admin", f'exec "{cache}/agent-dispatch/bin/run"')
    _write(app / "current-version", "2.0\n")
    _write(app / "last-known-good", "1.0\n")
    for version in ("1.0", "2.0"):
        (app / "versions" / version).mkdir(parents=True)
    _write(app / "versions/2.0/application.json", json.dumps({
        "name": "agent-dispatch", "commands": ["agent-dispatch", "agent-dispatch-admin"],
        "root_environment": "AGENT_DISPATCH_HOME", "default_directory": ".agent-dispatch",
    }))
    _write(app / "versions/2.0/runtime_application_binstubs.py", "raise AssertionError('not trusted')")
    legacy = suite / "agent-mcp"
    legacy.mkdir()
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    commands_on_path = {"agent-bridge": str(door), "agent-dispatch-admin": str(shadow)}
    monkeypatch.setattr(shutil, "which", commands_on_path.get)

    before = _file_inventory(tmp_path)
    document = convergence.plan(
        tmp_path, copilot, checkout, enumerate_processes=lambda: [
            ProcessInfo(-1, None, None, f'"{cache}/agent-bridge/run" private-argument', 500),
            ProcessInfo(-2, None, None, None),
            ProcessInfo(-3, None, str(app / "versions/1.0/bin/agent-dispatch"), "private-argument", 501),
        ],
    )
    assert before == _file_inventory(tmp_path)
    assert document["selector"]["value"] == "new"
    assert document["promoted_source"]["commit"] == "a" * 40
    assert document["user_marketplace"]["state"] == "remote-registration"
    assert document["checkout_marketplace"]["state"] == "matches-promoted"
    bridges, dispatch = document["applications"]
    references = {
        row["path"] for row in bridges["global_frontdoors"] if row["state"] == "legacy-cache-reference"
    }
    assert references == {str(door), str(win_door)}
    assert bridges["path_lookups"]["agent-bridge"] == str(door)
    assert dispatch["path_lookups"]["agent-dispatch-admin"] == str(shadow)
    assert any(row["state"] == "legacy-cache-reference" and row["path"] == str(shadow)
               for row in dispatch["global_frontdoors"])
    assert any(row["state"] == "matches-application-frontdoor" and row["path"] == str(clean_door)
               for row in dispatch["global_frontdoors"])
    assert dispatch["current"]["value"] == "2.0"
    assert dispatch["rollback"]["value"] == "1.0"
    assert dispatch["slots"] == [str(app / "versions/1.0"), str(app / "versions/2.0")]
    assert document["legacy_suite_directories"] == [str(legacy)]
    live = document["process_observations"]
    assert live["legacy_references"] == [{"pid": -1, "started": 500, "root": str(cache)}]
    assert live["application_slot_references"] == [
        {"pid": -3, "started": 501, "slot": str(app / "versions/1.0"), "directory_state": "observed"},
    ]
    assert live["processes_missing_identity"] == 2
    assert not live["proves_unused"]
    assert "private-argument" not in json.dumps(document)
    assert "example.com" not in json.dumps(document)


@pytest.mark.parametrize("legacy_name", [".sample", "sample-state"])
def test_opt_in_late_write_preview_distinguishes_legacy_edits_from_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_name: str,
) -> None:
    suite = states.suite_root(tmp_path)
    legacy, new = tmp_path / legacy_name, suite / "repos" / "sample"
    root = states.StateRoot("sample", "project", legacy, new)
    track = Path("worktrees") / "session.yaml"
    attempt = Path("worktrees") / "launch-attempts" / "attempt" / "observation.json"
    _write(legacy / track, "original tracking\n")
    _write(legacy / attempt, '{"status":"original"}')
    journal = states.new_journal(tmp_path, "legacy-to-new", "migration-1")
    states.copy_forward(tmp_path, states.StateMap(roots=[root]), journal)
    journal["state"] = "applied"
    states.write_journal(tmp_path, journal)
    follow.write_selected(tmp_path, migration_id="migration-1", direction="legacy-to-new",
                          selector="new", roots=[root.report()])
    _write(suite / "install-footprint", "new\n")
    _write(legacy / track, "late tracking\n")
    _write(legacy / attempt, '{"status":"late"}')
    _write(new / attempt, '{"status":"different"}')
    before = _file_inventory(tmp_path)

    default = convergence.plan(tmp_path, tmp_path / ".copilot", None, enumerate_processes=list)
    report = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_late_writes=True,
    )

    assert "late_legacy_writes" not in default
    observed = report["late_legacy_writes"]
    assert observed["state"] == "observed" and observed["inspected"] == 2
    assert {item["legacy"]: item["state"] for item in observed["findings"]} == {
        str(legacy / track): "legacy-only", str(legacy / attempt): "both-changed",
    }
    monkeypatch.setattr(convergence, "_LATE_PAIR_LIMIT", 1)
    partial = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_late_writes=True,
    )["late_legacy_writes"]
    assert partial["state"] == "partial" and partial["truncated"] and partial["inspected"] == 1
    assert before == _file_inventory(tmp_path)

    monkeypatch.setattr(convergence, "_LATE_PAIR_LIMIT", 128)
    for record in journal["entries"]:
        if record["source"] == str(legacy / track):
            record.pop("sha256Before")
        else:
            record["sha256After"] = "not-a-digest"
    states.write_journal(tmp_path, journal)
    invalid = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_late_writes=True,
    )["late_legacy_writes"]
    assert invalid["state"] == "partial" and invalid["inspected"] == 0
    assert invalid["unobserved"] == 2 and not invalid["truncated"] and not invalid["findings"]


def test_late_write_preview_refuses_untrusted_selection_id(tmp_path: Path) -> None:
    _write(states.suite_root(tmp_path) / "install-footprint", "new\n")
    follow.write_selected(tmp_path, migration_id="../wrong", direction="legacy-to-new", selector="new", roots=[])
    report = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_late_writes=True,
    )
    assert report["late_legacy_writes"]["reason"] == "selection-record-incompatible"


@pytest.mark.parametrize("invalid", [[], {}])
def test_late_write_preview_reports_malformed_journal_states(tmp_path: Path, invalid: object) -> None:
    _write(states.suite_root(tmp_path) / "install-footprint", "new\n")
    follow.write_selected(tmp_path, migration_id="migration-1", direction="legacy-to-new", selector="new", roots=[])
    journal = states.new_journal(tmp_path, "legacy-to-new", "migration-1")
    journal["state"] = invalid
    states.write_journal(tmp_path, journal)
    report = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_late_writes=True,
    )
    assert report["late_legacy_writes"]["reason"] == "journal-incompatible"


@pytest.mark.skipif(os.name != "posix", reason="user-systemd unit ownership")
@pytest.mark.parametrize(("override", "environment", "expected"), [
    ({}, "", "verified"),
    ({}, "EnvironmentFile=/example/foreign.env\n", "environment-unverified"),
    ({"NeedDaemonReload": "yes"}, "", "manager-evidence-incomplete"),
    ({"DropInPaths": "/example/override.conf"}, "", "manager-evidence-incomplete"),
    ({"FragmentPath": "/example/foreign.service"}, "", "foreign-or-unloaded"),
])
def test_posix_autostart_reports_selected_targets_without_mutating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: dict[str, str], environment: str, expected: str,
) -> None:
    suite = states.suite_root(tmp_path)
    units = tmp_path / ".config/systemd/user"
    vault, bridge, dispatch = (suite / "apps" / f"agent-{name}" for name in ("vault", "bridge", "dispatch"))
    _write(suite / "install-footprint", "new\n")
    monkeypatch.setattr(sys, "platform", "linux")
    names = {
        role: f"{role}-{hashlib.sha256(os.fsencode(root if role == 'agent-bridge' else str(root).lower())).hexdigest()[:12]}.service"
        for role, root in (("agent-vault", vault), ("agent-bridge", bridge), ("agent-dispatch", dispatch),
                           ("agent-dispatch-supervisor", dispatch))
    }

    def write_unit(role: str, directory: str, owner: str, command: str) -> None:
        extra = environment if role == "agent-vault" else ""
        _write(units / names[role], f"[Service]\nWorkingDirectory={directory}\nEnvironment={owner}\nExecStart={command}\n{extra}")

    write_unit(
        "agent-vault", str(vault), f"AGENT_VAULT_HOME={vault}",
        f'/bin/sh "{vault}/bin/vault-service.sh" "{vault}/versions/1.0/bin/python" "{vault}" '
        "--foreground --persistent --handoff-stdin --configuration-root /example/configuration",
    )
    write_unit("agent-bridge", f"{bridge}/.", f"AGENT_BRIDGE_INSTALL_DIR={bridge}", "/bin/bash bin/start-agent-bridge")
    write_unit(
        "agent-dispatch", str(dispatch), f"AGENT_DISPATCH_INSTALL_DIR={dispatch}",
        f'/usr/bin/env AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch /bin/bash "{tmp_path}/.agent-dispatch/bin/runtime-gate.sh" serve',
    )
    requested: list[tuple[str, ...]] = []
    dispatch_enabled = True

    def fake_systemctl(argv: Sequence[str]) -> tuple[int, str]:
        requested.append(tuple(argv))
        assert argv[0] == "show"
        rows = []
        for name in argv[argv.index("--") + 1:]:
            file = units / name
            enabled = name in {names["agent-vault"], "agent-vault.service"} or (
                name == names["agent-dispatch"] and dispatch_enabled
            )
            fields = {
                "Id": name, "LoadState": "loaded" if file.is_file() else "not-found",
                "UnitFileState": "enabled" if enabled else "disabled", "FragmentPath": str(file),
                "NeedDaemonReload": "no", "DropInPaths": "",
            }
            if name == names["agent-vault"]:
                fields.update(override)
            rows.append("".join(f"{key}={value}\n" for key, value in fields.items()))
        return 0, "\n".join(rows)

    inspect = autostart.inspect
    monkeypatch.setattr(autostart, "inspect", lambda home, **kw: inspect(home, systemctl=fake_systemctl, **kw))
    before = _file_inventory(tmp_path)
    plain = convergence.plan(tmp_path, tmp_path / ".copilot", None, enumerate_processes=list)
    assert "posix_autostart" not in plain and not requested
    report = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_posix_autostart=True,
    )["posix_autostart"]
    assert len(requested) == 1 and before == _file_inventory(tmp_path)
    assert report["state"] == "observed"
    assert {unit["role"]: unit["state"] for unit in report["units"]} == {
        "agent-vault": expected, "agent-bridge": "not-persistently-enabled",
        "agent-dispatch": "target-mismatch", "agent-dispatch-supervisor": "missing",
    }
    assert report["units"][0]["legacy_unit_state"] == "enabled"
    assert report["units"][2]["unit_file_state"] == "enabled"
    dispatch_enabled = False
    status = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_posix_autostart=True,
    )["posix_autostart"]["units"][2]
    assert status["state"] == "target-mismatch" and status["unit_file_state"] == "disabled"


@pytest.mark.parametrize("extra", ["", "ExecStartPre=/bin/bash /legacy/start\n",
                                   "ExecCondition=/legacy/check\n", "ExecStartPost=/legacy/after\n",
                                   "Environment=\n", "RootDirectory=/example/root\n",
                                   "RootImage=/example/root.img\n"])
def test_bridge_target_accepts_escaped_home_but_not_supplemental_startup(
    tmp_path: Path, extra: str,
) -> None:
    root = tmp_path / "home%name" / "agent-bridge"
    escaped = str(root).replace("%", "%%")
    text = (
        f"[Service]\nExecStart=/bin/bash bin/start-agent-bridge\nWorkingDirectory={escaped}/.\n"
        f'Environment="AGENT_BRIDGE_INSTALL_DIR={escaped}"\n{extra}'
    )
    assert autostart._target_matches(text, "agent-bridge", "agent-bridge.service", root) is (not extra)


@pytest.mark.skipif(os.name != "posix", reason="user-systemd unit ownership")
@pytest.mark.parametrize(("short", "profile"), [
    (False, "owner % name"),
    (False, r"owner\name%"),
    (True, "owner % name"),
])
def test_convergence_requires_the_published_bridge_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short: bool, profile: str,
) -> None:
    repo = Path(__file__).resolve().parents[2]
    source = repo / "plugins/agent-bridge/src/agent_bridge/boot_enrollment.py"
    parsed = ast.parse(source.read_text(encoding="utf-8"))
    # Use the actual pure renderer without installing Bridge in Worktree Manager.
    helpers = ast.Module(body=[
        node for node in parsed.body
        if isinstance(node, ast.FunctionDef) and node.name in {"render_unit", "_literal_path"}
    ], type_ignores=[])
    scope: dict[str, Any] = {"Path": Path}
    exec(compile(helpers, str(source), "exec"), scope)
    home = tmp_path / profile
    root = states.suite_root(home) / "apps/agent-bridge"
    launcher = home / ".local/bin/agent-bridge"
    text = scope["render_unit"](root, launcher)
    name = autostart._selected_unit("agent-bridge", root)
    path = _write(home / ".config/systemd/user" / name, text)
    evidence = {
        "Id": name, "LoadState": "loaded", "UnitFileState": "enabled", "FragmentPath": str(path),
        "NeedDaemonReload": "no", "DropInPaths": "",
    }
    _write(states.suite_root(home) / "install-footprint", "new\n")
    version = "1.0"
    _write(root / "current-version", version + "\n")
    slot = root / "versions" / (_short_runtime_slot.short_runtime_name(version) if short else version)
    _write(slot / "application.json", json.dumps({
        "name": "agent-bridge", "commands": ["agent-bridge"],
        "root_environment": "AGENT_BRIDGE_INSTALL_DIR", "default_directory": ".agent-bridge",
    }))
    options: dict[str, tuple[Path, str]] = {}
    companion = launcher.with_name("agent-bridge-select-slot.py")
    if short:
        _write(slot / ".runtime-slot-ownership.json", json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
            "runtime": {"version": version, "root": str(slot)},
        }))
        source_reader = _short_runtime_slot.__file__
        assert source_reader is not None
        reader = Path(source_reader).read_text(encoding="utf-8")
        _write(slot / ".runtime-bootstrap/_short_runtime_slot.py", reader)
        python = slot / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        bootstrap = tmp_path / "python base/bin/python3.12"
        bootstrap.parent.mkdir(parents=True)
        shutil.copyfile(Path(sys.executable).resolve(strict=True), bootstrap)
        bootstrap.chmod(0o700)
        shutil.copyfile(bootstrap, python)
        python.chmod(0o700)
        _write(
            python.parent.parent / "pyvenv.cfg",
            f"home = {bootstrap.parent}\nimplementation = CPython\nversion_info = 3.12.11\n",
        ).chmod(0o600)
        options["short_selector"] = (bootstrap, reader)
    trusted = runpy.run_path(str(repo / "libs/installer-engine/runtime_application_binstubs.py"))
    monkeypatch.setattr(convergence, "_launcher_renderer", lambda: trusted["global_binstubs"])
    monkeypatch.setattr(sys, "platform", "linux")
    inspect = autostart.inspect

    def systemctl(args: Sequence[str]) -> tuple[int, str]:
        assert args[0] == "show" and name in args
        return 0, "".join(f"{key}={value}\n" for key, value in evidence.items())

    monkeypatch.setattr(autostart, "inspect", lambda home, **kw: inspect(home, systemctl=systemctl, **kw))

    def state() -> str:
        report = convergence.plan(
            home, home / ".copilot", None, enumerate_processes=list, inspect_posix_autostart=True,
        )["posix_autostart"]
        return str(next(row["state"] for row in report["units"] if row["role"] == "agent-bridge"))

    assert state() == "launcher-unverified"
    published = trusted["global_binstubs"](
        "agent-bridge", "AGENT_BRIDGE_INSTALL_DIR", ".agent-bridge", root=root, **options,
    )
    _write(launcher, "not the selected publication\n").chmod(0o700)
    assert state() == "launcher-unverified"
    other = states.suite_root(home) / "apps/fixture-tool"
    _write(other / "current-version", "1.0\n")
    _write(other / "versions/1.0/application.json", json.dumps({
        "name": "fixture-tool", "commands": ["agent-bridge"],
        "root_environment": "FIXTURE_TOOL_HOME", "default_directory": ".fixture-tool",
    }))
    other_launcher = trusted["global_binstubs"](
        "agent-bridge", "FIXTURE_TOOL_HOME", ".fixture-tool", root=other,
    )[launcher.name]
    _write(launcher, other_launcher).chmod(0o700)
    report = convergence.plan(home, home / ".copilot", None, enumerate_processes=list, inspect_posix_autostart=True)
    other_row = next(row for row in report["applications"] if row["application"] == "fixture-tool")
    assert any(
        door["path"] == str(launcher) and door["state"] == "matches-application-frontdoor"
        and door["target"] == str(other) for door in other_row["global_frontdoors"]
    )
    assert state() == "launcher-unverified"
    _write(launcher, published[launcher.name]).chmod(0o600)
    assert state() == "launcher-unverified"
    launcher.chmod(0o700)
    if short:
        assert state() == "launcher-unverified"
        _write(companion, "not the selected companion\n").chmod(0o600)
        assert state() == "launcher-unverified"
        _write(companion, published[companion.name]).chmod(0o600)
        assert state() == "launcher-unverified"
        entry = _write(slot / "agent-bridge.sh", "#!/bin/sh\nexit 0\n")
        entry.chmod(0o600)
        assert state() == "launcher-unverified"
        entry.chmod(0o700)
    assert state() == "verified"
    if not short:
        legacy_root = home / ".agent-bridge"
        legacy = _write(
            path.with_name("agent-bridge.service"),
            f"[Service]\nWorkingDirectory={legacy_root}\nExecStart=/bin/bash bin/start-agent-bridge\n",
        )
        wants = path.parent / "default.target.wants"
        wants.mkdir()
        legacy_link, selected_link = wants / legacy.name, wants / name
        legacy_link.symlink_to(legacy)

        def migration_systemctl(args: Sequence[str]) -> tuple[int, str]:
            if args[0] == "is-active":
                return 0, "\n".join("inactive" for _ in args[1:])
            assert list(args) == ["daemon-reload"]
            return 0, ""

        manager = registrations.Registrations(
            home, backends.SystemdBackend(path.parent, systemctl=migration_systemctl), windows=False,
        )
        assert manager.hold("apply", registrations.LEGACY)["held"] == [f"systemd-unit:{legacy.name}"]
        selected_link.symlink_to(path)
        assert manager.hold("rollback", registrations.NEW)["held"] == [f"systemd-unit:{name}"]
        restored, errors = manager.align("rollback", registrations.LEGACY)
        assert not errors and restored["enabled"] == [f"systemd-unit:{legacy.name}"]
        assert legacy_link.resolve(strict=True) == legacy and not selected_link.is_symlink()
        assert path.read_text() == text
        manager.hold("reapply", registrations.LEGACY)
        restored, errors = manager.align("reapply", registrations.NEW)
        assert not errors and restored["enabled"] == [f"systemd-unit:{name}"]
        assert selected_link.resolve(strict=True) == path and not legacy_link.is_symlink()
    if short:
        wrong = _write(tmp_path / "another program", "#!/bin/sh\nexit 1\n")
        wrong.chmod(0o700)
        wrong_publication = trusted["global_binstubs"](
            "agent-bridge", "AGENT_BRIDGE_INSTALL_DIR", ".agent-bridge", root=root,
            short_selector=(wrong, options["short_selector"][1]),
        )
        assert wrong_publication[companion.name] == published[companion.name]
        _write(launcher, wrong_publication[launcher.name]).chmod(0o700)
        assert state() == "launcher-unverified"
        _write(launcher, published[launcher.name] + "bootstrap=/bin/false\n").chmod(0o700)
        assert state() == "launcher-unverified"
        _write(launcher, published[launcher.name]).chmod(0o700)

    _write(path, text.replace("KillMode=process", "KillMode=control-group"))
    assert state() == "target-mismatch"
    _write(path, text.replace("KillMode=process", "EnvironmentFile=/example/escape.env\nKillMode=process"))
    assert state() == "environment-unverified"


@pytest.mark.skipif(os.name != "posix", reason="POSIX launcher configuration escapes")
def test_vault_accepts_literal_configuration_root_escapes(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    text = (
        f"[Service]\nWorkingDirectory={root}\nEnvironment=AGENT_VAULT_HOME={root}\n"
        f'ExecStart=/bin/sh "{root}/bin/vault-service.sh" "{root}/versions/1.0/bin/python" '
        f'"{root}" --foreground --persistent --handoff-stdin --configuration-root "/example/%%literal$$name"\n'
    )
    assert autostart._target_matches(text, "agent-vault", "agent-vault.service", root)
    assert not autostart._target_matches(
        text.replace("%%literal$$name", "%h/$name"), "agent-vault", "agent-vault.service", root,
    )
    assert autostart._target_matches(
        text.rstrip() + " --native-default-owner\n", "agent-vault", "agent-vault.service", root,
    )
    assert not autostart._target_matches(
        text.rstrip() + " --stop\n", "agent-vault", "agent-vault.service", root,
    )
    assert not autostart._target_matches(
        text.replace(' "/example/%%literal$$name"', ""), "agent-vault", "agent-vault.service", root,
    )


@pytest.mark.skipif(os.name != "posix", reason="Linux boot publication")
@pytest.mark.parametrize("short", [False, True], ids=["retained-ordinary", "compact"])
def test_vault_convergence_attests_the_stable_boot_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short: bool,
) -> None:
    repo = Path(__file__).resolve().parents[2]
    source = repo / "plugins/agent-vault/src/agent_vault/boot_enrollment.py"
    parsed = ast.parse(source.read_text(encoding="utf-8"))
    helpers = ast.Module(body=[
        node for node in parsed.body
        if isinstance(node, ast.FunctionDef) and node.name in {"render_unit", "_literal", "_token"}
    ], type_ignores=[])
    scope: dict[str, Any] = {"Path": Path, "BOOT_SCRIPT": "vault-foreground-boot.py"}
    exec(compile(helpers, str(source), "exec"), scope)
    root = states.suite_root(tmp_path) / "apps/agent-vault"
    name = autostart._selected_unit("agent-vault", root)
    version = "1.0"
    slot = root / "versions" / (_short_runtime_slot.short_runtime_name(version) if short else version)
    _write(states.suite_root(tmp_path) / "install-footprint", "new\n")
    _write(root / "current-version", version + "\n")
    if short:
        _write(slot / ".runtime-slot-ownership.json", json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
            "runtime": {"version": version, "root": str(slot)},
        }))
    _write(slot / "application.json", json.dumps({
        "name": "agent-vault", "commands": ["agent-vault"],
        "root_environment": "AGENT_VAULT_HOME", "default_directory": ".agent-vault",
    }))
    reader_path = _short_runtime_slot.__file__
    assert reader_path is not None
    reader = Path(reader_path).read_text(encoding="utf-8")
    _write(slot / ".runtime-bootstrap/_short_runtime_slot.py", reader)
    bootstrap = tmp_path / "python base/bin/python3.12"
    bootstrap.parent.mkdir(parents=True)
    shutil.copyfile(Path(sys.executable).resolve(strict=True), bootstrap)
    bootstrap.chmod(0o700)
    text = scope["render_unit"](
        root, bootstrap, "/example/project", "/example/settings.json", unit=name, native_default=True,
    )
    fragment = _write(tmp_path / ".config/systemd/user" / name, text)
    python = slot / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    shutil.copyfile(bootstrap, python)
    python.chmod(0o700)
    metadata = _write(
        python.parent.parent / "pyvenv.cfg",
        f"home = {bootstrap.parent}\nversion = 3.12.11\nexecutable = {bootstrap}\n",
    )
    metadata.chmod(0o600)
    renderers = runpy.run_path(str(repo / "libs/installer-engine/runtime_application_binstubs.py"))
    monkeypatch.setattr(convergence, "_launcher_renderer", lambda name="global_binstubs": renderers[name])
    monkeypatch.setattr(sys, "platform", "linux")
    inspect = autostart.inspect

    def systemctl(args: Sequence[str]) -> tuple[int, str]:
        assert args[0] == "show" and name in args
        return 0, (
            f"Id={name}\nLoadState=loaded\nUnitFileState=enabled\nFragmentPath={fragment}\n"
            "NeedDaemonReload=no\nDropInPaths=\n"
        )

    monkeypatch.setattr(autostart, "inspect", lambda home, **kw: inspect(home, systemctl=systemctl, **kw))

    def state() -> str:
        report = convergence.plan(
            tmp_path, tmp_path / ".copilot", None, enumerate_processes=list, inspect_posix_autostart=True,
        )["posix_autostart"]
        return str(next(row["state"] for row in report["units"] if row["role"] == "agent-vault"))

    assert state() == "launcher-unverified"
    entry = root / "vault-foreground-boot.py"
    _write(entry, "not the selected boot entry\n").chmod(0o600)
    assert state() == "launcher-unverified"
    boot_body = renderers["vault_foreground_boot"](reader)
    _write(entry, renderers["pinned_vault_boot"](root, bootstrap, boot_body)).chmod(0o600)
    assert state() == "launcher-unverified"
    marker = _write(slot / ".install-complete.json", json.dumps({
        "version": "another-version", "completed_at": "fixture", "pid": 1,
    }))
    marker.chmod(0o600)
    helper = _write(slot / ".runtime-bootstrap/versioned_runtime.py", "raise AssertionError('not executed')\n")
    helper.chmod(0o600)
    command = _write(slot / "agent-vault.sh", "#!/bin/sh\nexit 1\n")
    command.chmod(0o700)
    assert state() == "launcher-unverified"
    marker.write_text(json.dumps({"version": version, "completed_at": "fixture", "pid": 1}))
    assert state() == "launcher-unverified"
    shutil.copyfile(repo / "libs/versioned-runtime/versioned_runtime.py", helper)
    companions = [helper.with_name(f"versioned_runtime_{kind}.py") for kind in ("leases", "construction")]
    python.chmod(0o600)
    assert state() == "launcher-unverified"
    python.chmod(0o700)
    assert state() == "launcher-unverified"
    for companion in companions:
        shutil.copyfile(repo / "libs/versioned-runtime" / companion.name, companion)
        companion.chmod(0o600)
    assert state() == "verified"
    for companion in companions:
        absent = companion.with_suffix(".absent")
        companion.rename(absent)
        assert state() == "launcher-unverified"
        absent.rename(companion)
    helper.rename(helper.with_suffix(".absent"))
    assert state() == "launcher-unverified"
    helper.with_suffix(".absent").rename(helper)
    command.rename(command.with_suffix(".absent"))
    assert state() == "launcher-unverified"
    command.with_suffix(".absent").rename(command)
    assert state() == "verified"
    for path in ("run/agent-vault.sock", "run/agent-vault-service.pid", "logs/agent-vault-service.log"):
        _write(fragment, text.replace(str(root / path), str(tmp_path / ".agent-vault" / path)))
        assert state() == "target-mismatch"
    _write(fragment, text)
    wrong = _write(tmp_path / "another program", "#!/bin/sh\nexit 1\n")
    wrong.chmod(0o700)
    _write(fragment, text.replace(str(bootstrap), str(wrong)))
    assert state() == "launcher-unverified"
    _write(fragment, text)
    metadata.write_text(f"home = {bootstrap.parent}\nversion = 3.12.11\nexecutable = {wrong}\n")
    assert state() == "launcher-unverified"
    replacement = tmp_path / "new base/bin/python3.12"
    replacement.parent.mkdir(parents=True)
    shutil.copyfile(bootstrap, replacement)
    replacement.chmod(0o700)
    metadata.write_text(f"home = {bootstrap.parent}\nversion = 3.12.11\nexecutable = {bootstrap}\n")
    incoming = root / "versions/2.0"
    shutil.copytree(slot, incoming)
    _write(incoming / marker.name, json.dumps({"version": "2.0", "completed_at": "fixture", "pid": 1}))
    _write(
        incoming / metadata.relative_to(slot),
        f"home = {replacement.parent}\nversion = 3.12.11\nexecutable = {replacement}\n",
    ).chmod(0o600)
    for selected in ("2.0", version, "2.0"):
        (root / "current-version").write_text(selected + "\n")
        assert state() == "verified"
    _write(fragment, text.replace(str(bootstrap), str(replacement)))
    assert state() == "launcher-unverified"
    _write(fragment, text)
    bootstrap.write_bytes(b"replacement")
    assert state() == "launcher-unverified"
    bootstrap.unlink()
    bootstrap.symlink_to(bootstrap.name)
    assert state() == "launcher-unverified"


@pytest.mark.parametrize(("role", "filename"), [
    ("agent-dispatch", "service.env"), ("agent-dispatch-supervisor", "supervisor.env"),
])
def test_canonical_optional_environment_file_is_unverified_when_present(
    tmp_path: Path, role: str, filename: str,
) -> None:
    path = tmp_path / filename
    optional_file = f"[Service]\nEnvironmentFile=-{path}\n"
    assert autostart._startup_environment_observed(optional_file, role, tmp_path)
    _write(path, "AGENT_DISPATCH_INSTALL_DIR=/example/legacy\n")
    assert not autostart._startup_environment_observed(optional_file, role, tmp_path)
    assert not autostart._startup_environment_observed(
        '[Service]\nEnvironment="BASH_ENV=/example/legacy.sh"\n', "agent-bridge", tmp_path,
    )


@pytest.mark.parametrize("mirror", [False, True])
def test_source_provenance_preview_never_calls_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mirror: bool,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    copilot = tmp_path / ".copilot"
    market = suite / "main-marketplace" if mirror else tmp_path / "promoted-checkout"
    _marketplace(market)
    _write(market / ".github/release-pipeline-state.json", json.dumps({
        "last_promotion": {"dev_head": "a" * 40},
    }))
    _write(suite / "install-footprint", "new\n")
    _write(copilot / "settings.json", json.dumps({
        "extraKnownMarketplaces": {
            "copilot-extensions": {"source": {"source": "directory", "path": str(market)}},
        },
    }))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    if mirror:
        _write(suite / "main-marketplace-state.json", json.dumps({
            "schema": "copilot-extensions.main-marketplace", "version": 1,
            "commit": "b" * 40, "tree": "c" * 40, "dev_head": "a" * 40, "path": str(market),
        }))
    else:
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        subprocess.run(
            ["git", "-C", str(market), "init", "--quiet", "--template="],
            env=env, check=True, timeout=30, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _write(suite / "promoted-footprint-override.json", json.dumps({
            "schema": "copilot-extensions.promoted-footprint-override", "version": 1,
            "path": str(market),
        }))

    def forbid_process(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("marketplace preview must not invoke a subprocess")

    monkeypatch.setattr(subprocess, "run", forbid_process)
    before = _file_inventory(tmp_path)
    result = convergence.plan(tmp_path, copilot, None, enumerate_processes=list)
    assert before == _file_inventory(tmp_path)
    assert result["user_marketplace"]["state"] == "matches-promoted"
    assert result["promoted_source"]["commit"] == ("b" if mirror else "a") * 40
    assert result["promoted_source"]["revision_role"] == ("mirror-commit" if mirror else "pipeline-dev-head")
    if mirror:
        monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(tmp_path / "missing"))
        overridden = convergence.plan(tmp_path, copilot, None, enumerate_processes=list)
        assert overridden["promoted_source"]["state"] == "unknown"


def test_unreadable_evidence_is_not_absence_or_retirement_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> list[ProcessInfo]:
        raise PermissionError("private diagnostic detail")

    copilot = tmp_path / ".copilot"
    settings = _write(copilot / "settings.json", '{"extraKnownMarketplaces":')
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    result = convergence.plan(tmp_path, copilot, None, enumerate_processes=unavailable)
    assert result["user_marketplace"]["unreadable_files"] == [str(settings)]
    assert result["process_observations"]["state"] == "unknown"
    assert result["retirement"]["state"] == "report-only"
    assert "private diagnostic detail" not in json.dumps(result)


def test_positive_process_evidence_survives_incomplete_installation_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    versions = tmp_path / ".copilot-extensions/apps/agent-dispatch/versions"
    old_slot = versions / "1.0"
    legacy = tmp_path / ".agent-index"
    real_directories = convergence._directories

    def incomplete(root: Path, pattern: Any) -> tuple[list[Path], bool]:
        return ([], False) if root == versions else real_directories(root, pattern)

    monkeypatch.setattr(convergence, "_directories", incomplete)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    result = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, enumerate_processes=lambda: [
            ProcessInfo(-1, None, str(old_slot / "bin/run"), None, 500),
            ProcessInfo(-2, None, str(legacy / "bin/run"), None, 501),
        ],
    )["process_observations"]
    assert result["application_slot_references"] == [
        {"pid": -1, "started": 500, "slot": str(old_slot), "directory_state": "unknown"},
    ]
    assert result["legacy_references"] == [{"pid": -2, "started": 501, "root": str(legacy)}]


@pytest.mark.parametrize("recovery", [False, True])
def test_real_cli_preview_does_not_wait_or_write_during_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], recovery: bool,
) -> None:
    from worktree_manager import __main__ as manager
    from worktree_manager import footprint_follow as follow
    from worktree_manager import terminal_launch

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    monkeypatch.setattr(follow, "FENCE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(manager, "accept_inherited_engine_command", lambda: None)
    monkeypatch.setattr(terminal_launch, "validate_or_exit", lambda: None)
    real_plan = convergence.plan
    monkeypatch.setattr(
        convergence, "plan",
        lambda home, copilot, checkout, **options: real_plan(
            home, copilot, checkout, enumerate_processes=list, **options,
        ),
    )
    if recovery:
        _write(tmp_path / ".copilot-extensions/install-footprint", "broken\n")
        follow.hold_recovery(tmp_path, "preview-fixture")
    else:
        follow.raise_fence(tmp_path, "preview-fixture", 60)
    before = _file_inventory(tmp_path)
    assert manager.main(["doctor", "--footprint-convergence", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "read-only"
    assert before == _file_inventory(tmp_path)
    assert manager.main(["doctor", "--apply-daemon-health"]) == 75


def test_doctor_routes_preview_without_admitting_apply(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import doctor_cli

    def report(*_args: object, **options: object) -> dict[str, object]:
        return {
            "schema": convergence.SCHEMA, "version": 1, "late": options["inspect_late_writes"],
            "autostart": options["inspect_posix_autostart"],
        }

    monkeypatch.setattr(convergence, "plan", report)
    assert doctor_cli.cmd_doctor([
        "--footprint-convergence", "--inspect-late-writes", "--inspect-posix-autostart", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema": convergence.SCHEMA, "version": 1, "late": True, "autostart": True,
    }
    with pytest.raises(SystemExit) as exc:
        doctor_cli.cmd_doctor(["--footprint-convergence", "--apply-daemon-health"])
    assert exc.value.code == 2


@pytest.mark.parametrize("malformed", [False, True])
def test_retirement_preview_uses_native_barriers_without_mutating_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, malformed: bool,
) -> None:
    from worktree_manager import footprint_retirement_plan

    suite = tmp_path / ".copilot-extensions"
    app = suite / "apps/agent-worktrees"
    versions = app / "versions"
    for name in ("1.0", "2.0", "3.0", "4.0", "5.0"):
        (versions / name).mkdir(parents=True)
    _write(suite / "install-footprint", "new\n")
    _write(app / "current-version", "5.0\n")
    _write(app / "last-known-good", "4.0\n")
    _write(app / "runtime-references.json", json.dumps({
        "schema": "copilot-extensions.runtime-references", "version": 2 if malformed else 1,
        "owners": {"lifecycle/private-owner": ["3.0", "5.0"]},
        **({"transaction": {"owner": "fixture", "token": "a" * 64}} if malformed else {}),
    }))
    _write(versions / "5.0/versioned_runtime_leases.py", "raise AssertionError('untrusted slot helper')")
    root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr(footprint_retirement_plan, "_runtime_scripts", lambda: root / "libs/versioned-runtime")
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    before = _file_inventory(tmp_path)
    document = convergence.plan(
        tmp_path, tmp_path / ".copilot", None, plan_retirement=True,
        enumerate_processes=lambda: [
            ProcessInfo(-1, None, str(versions / "2.0/bin/run"), None, 500),
        ],
    )
    assert before == _file_inventory(tmp_path)
    review = document["retirement"]["slot_review"]
    assert review["state"] == "report-only"
    assert "process-observation-incomplete" in review["blockers"]
    [row] = review["applications"]
    records = {Path(slot["path"]).name: slot for slot in row["slots"]}
    assert records["1.0"]["disposition"] == "owner-review-required"
    assert records["2.0"]["observed_protection"] == ["observed-process-reference"]
    assert records["4.0"]["observed_protection"] == ["rollback-selector"]
    assert "current-selector" in records["5.0"]["observed_protection"]
    if malformed:
        assert "runtime-reference-evidence-unavailable" in row["blockers"]
        assert records["3.0"]["disposition"] == "owner-review-required"
    else:
        assert not row["blockers"]
        assert records["3.0"]["observed_protection"] == ["durable-runtime-reference"]
    assert "private-owner" not in json.dumps(document)
