from __future__ import annotations

import hashlib
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path

import pytest

from agent_procutil._short_runtime_slot import short_runtime_name
from agent_vault import boot_enrollment as boot
from agent_vault import cli, config, configuration
from agent_vault._peer_launch import _vault_service_suffix

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux user systemd enrollment")


@pytest.fixture
def deployed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, bytes, list[str]]:
    root = tmp_path / ".copilot-extensions/apps/agent-vault"
    root.mkdir(parents=True)
    legacy = tmp_path / ".agent-vault"
    path = tmp_path / ".config/systemd/user" / boot.UNIT
    path.parent.mkdir(parents=True)
    original = (
        "[Unit]\nDescription=agent-vault -- local KeePassXC-backed secret store\nAfter=default.target\n"
        "\n[Service]\nType=simple\nEnvironment=PYTHONUTF8=1\n"
        f"Environment=AGENT_VAULT_HOME={legacy}\n"
        f"Environment=AGENT_VAULT_RUN_DIR={legacy}/run\n"
        f"Environment=AGENT_VAULT_CORE_RUN_DIR={legacy}/core\n"
        f"Environment=AGENT_VAULT_CACHE_DIR={legacy}/cache\n"
        f"Environment=AGENT_VAULT_SOCKET={legacy}/run/vault.sock\n"
        f"WorkingDirectory={legacy}\n"
        "Environment=AGENT_VAULT_PIPE=legacy-windows-pipe\n"
        f"Environment=AGENT_VAULT_PID={legacy}/run/vault.pid\n"
        f"Environment=AGENT_VAULT_LOG={legacy}/run/vault.log\n"
        "Environment=AGENT_VAULT_TASK_NAME=AgentVault\nEnvironment=AGENT_VAULT_SYSTEMD_UNIT=agent-vault.service\n"
        "Environment=AGENT_VAULT_INSTALLATION_ID=\n"
        'Environment="AGENT_VAULT_CONFIG=/example/config/settings.json"\n'
        f'ExecStart=/bin/sh "{legacy}/bin/vault-service.sh" '
        f'"{legacy}/versions/release/bin/python" "{legacy}" '
        '--foreground --persistent --handoff-stdin --configuration-root "/example/config"\n'
        "Restart=on-failure\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
    ).encode()
    path.write_bytes(original)
    path.chmod(0o644)
    link = path.parent / "default.target.wants" / path.name
    selected = path.with_name(f"agent-vault-{_vault_service_suffix(str(root))}.service")
    calls: list[str] = []

    def native(*args: str) -> str:
        action = args[2]
        calls.append(action)
        if action == "show":
            observed = path.parent / args[-1]
            assert observed in (path, selected)
            directory = root if observed == selected else legacy
            enabled = (link.parent / observed.name).is_symlink()
            return (
                f"LoadState={'loaded' if observed.is_file() else 'not-found'}\n"
                f"UnitFileState={'enabled' if enabled else 'disabled'}\nFragmentPath={observed}\n"
                f"DropInPaths=\nWorkingDirectory={directory}\n"
            )
        if action == "verify":
            assert "AGENT_VAULT_PIPE" not in Path(args[-1]).read_text()
        elif action == "enable":
            assert args[-1] == selected.name
            link.parent.mkdir(exist_ok=True)
            selected_link = link.parent / selected.name
            selected_link.symlink_to(selected)
        else:
            assert action == "daemon-reload"
        return ""

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(boot, "_directory", lambda path: None)
    monkeypatch.setattr(boot, "_selected", lambda home: (root, home / ".local/bin/agent-vault"))
    monkeypatch.setattr(boot, "_native", native)
    monkeypatch.setattr(configuration, "runtime_activation", lambda: True)
    monkeypatch.setattr(configuration, "service_configuration_root", lambda cwd=None: "/example/config")
    monkeypatch.setattr(config, "configuration_selection", lambda cwd=None, strict=False: (None, True))
    monkeypatch.setenv(config.CONFIG_ENV, "/example/config/settings.json")
    return root, path, original, calls


def test_enrollment_requires_exact_held_preimage_and_never_restarts(
    deployed: tuple[Path, Path, bytes, list[str]],
) -> None:
    root, path, original, calls = deployed
    expected = hashlib.sha256(original).hexdigest()
    preview = boot.enroll(dry_run=True, expect_sha256=None)
    assert expected in preview and "AGENT_VAULT_PIPE" not in preview
    assert "--native-default-owner" in preview
    with pytest.raises(ValueError, match="exact SHA-256"):
        boot.enroll(dry_run=False, expect_sha256="changed")
    assert calls and set(calls) == {"show"}
    assert path.read_bytes() == original
    calls.clear()
    assert "no daemon restart" in boot.enroll(dry_run=False, expect_sha256=expected)
    name = f"agent-vault-{_vault_service_suffix(str(root))}.service"
    selected = path.with_name(name)
    assert "AGENT_VAULT_PIPE" not in selected.read_text()
    assert path.read_bytes() == original
    assert (path.parent / "default.target.wants" / name).resolve(strict=True) == selected
    assert not (path.parent / "default.target.wants" / path.name).exists()
    assert set(calls) == {"show", "verify", "daemon-reload", "enable"}


def test_refuses_enablement_if_selection_changes_during_reload(
    deployed: tuple[Path, Path, bytes, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, legacy, _, calls = deployed
    legacy.unlink()
    fixture_native = boot._native

    def native(*args: str) -> str:
        result = fixture_native(*args)
        if args[2] == "daemon-reload":
            monkeypatch.setattr(boot, "_selected", lambda home: (home, home / ".local/bin/agent-vault"))
        return result

    monkeypatch.setattr(boot, "_native", native)
    with pytest.raises(ValueError, match="publication changed before enablement"):
        boot.enroll(dry_run=False, expect_sha256=None)
    assert "enable" not in calls and not (legacy.parent / "default.target.wants").exists()


def test_rollback_and_reapply_preserve_both_boot_registrations(
    deployed: tuple[Path, Path, bytes, list[str]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, legacy, original, calls = deployed
    selected = legacy.with_name(f"agent-vault-{_vault_service_suffix(str(root))}.service")
    wants = legacy.parent / "default.target.wants"
    wants.mkdir()
    (wants / legacy.name).symlink_to(legacy)
    repo = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo / "worktree-manager/src"))
    backends = import_module("worktree_manager.footprint_migration_registration_backends")
    registrations = import_module("worktree_manager.footprint_migration_registrations")

    def systemctl(args: Sequence[str]) -> tuple[int, str]:
        if args[0] == "is-active":
            return 0, "\n".join("inactive" for _ in args[1:])
        assert tuple(args) == ("daemon-reload",)
        return 0, ""

    manager = registrations.Registrations(
        tmp_path, backends.SystemdBackend(legacy.parent, systemctl=systemctl), windows=False,
    )
    with pytest.raises(ValueError, match="must already be disabled"):
        boot.enroll(dry_run=True, expect_sha256=None)
    assert manager.hold("apply", registrations.LEGACY)["held"] == [f"systemd-unit:{legacy.name}"]
    expected = hashlib.sha256(original).hexdigest()
    boot.enroll(dry_run=False, expect_sha256=expected)
    selected_content = selected.read_bytes()
    autostart = import_module("worktree_manager.footprint_posix_autostart")
    launcher = tmp_path / ".local/bin/agent-vault"
    launcher.parent.mkdir(parents=True)
    renderer = runpy.run_path(str(repo / "libs/installer-engine/runtime_application_binstubs.py"))
    launcher.write_text(renderer["global_binstubs"](
        "agent-vault", "AGENT_VAULT_HOME", ".agent-vault", root=root,
    )[launcher.name])
    launcher.chmod(0o700)

    def status(args: Sequence[str]) -> tuple[int, str]:
        assert args[0] == "show" and selected.name in args and legacy.name in args
        return 0, "\n".join(
            f"Id={fragment.name}\nLoadState=loaded\nUnitFileState={state}\n"
            f"FragmentPath={fragment}\nNeedDaemonReload=no\nDropInPaths=\n"
            for fragment, state in ((selected, "enabled"), (legacy, "disabled"))
        )

    def vault_boot_row(owner: Path) -> dict[str, str]:
        summary = autostart.inspect(
            tmp_path, systemctl=status, read_unit=lambda fragment, _limit: fragment.read_bytes(),
            qualified_frontdoors=frozenset({(launcher, owner)}),
        )
        return dict(next(row for row in summary["units"] if row["role"] == "agent-vault"))

    assert vault_boot_row(root.with_name("other-app"))["state"] == "launcher-unverified"
    vault_row = vault_boot_row(root)
    assert vault_row["unit"] == selected.name and vault_row["state"] == "verified"
    assert vault_row["legacy_unit"] == legacy.name and vault_row["legacy_unit_state"] == "disabled"
    assert set(registrations.read_ledger(tmp_path)) == {f"systemd-unit:{legacy.name}"}
    assert manager.hold("rollback", registrations.NEW)["held"] == [f"systemd-unit:{selected.name}"]
    restored, errors = manager.align("rollback", registrations.LEGACY)
    assert not errors and restored["enabled"] == [f"systemd-unit:{legacy.name}"]
    assert (wants / legacy.name).resolve(strict=True) == legacy and not (wants / selected.name).exists()
    assert legacy.read_bytes() == original and selected.read_bytes() == selected_content
    manager.hold("reapply", registrations.LEGACY)
    restored, errors = manager.align("reapply", registrations.NEW)
    assert not errors and restored["enabled"] == [f"systemd-unit:{selected.name}"]
    assert (wants / selected.name).resolve(strict=True) == selected and not (wants / legacy.name).exists()
    assert legacy.read_bytes() == original and selected.read_bytes() == selected_content
    calls.clear()
    boot.enroll(dry_run=False, expect_sha256=expected)
    assert "enable" not in calls


def test_never_overwrites_a_foreign_same_name_unit(
    deployed: tuple[Path, Path, bytes, list[str]],
) -> None:
    _, path, original, calls = deployed
    foreign = original.replace(b"/bin/sh", b"/bin/other")
    path.write_bytes(foreign)
    with pytest.raises(ValueError, match="not the historical owner"):
        boot.enroll(dry_run=False, expect_sha256=hashlib.sha256(foreign).hexdigest())
    assert calls == ["show"]
    assert path.read_bytes() == foreign


@pytest.mark.parametrize("override", [
    "ExecStartPre=/bin/true", "EnvironmentFile=/example/other.env", "RootDirectory=/example/root",
    "Environment=", "Environment=PYTHONPATH=/example/override", "WorkingDirectory=/example/duplicate",
])
def test_matching_launcher_does_not_authorize_replacing_custom_directives(
    deployed: tuple[Path, Path, bytes, list[str]], override: str,
) -> None:
    _, path, original, calls = deployed
    modified = original.replace(b"[Service]\n", f"[Service]\n{override}\n".encode())
    path.write_bytes(modified)
    with pytest.raises(ValueError, match="not the historical owner"):
        boot.enroll(dry_run=False, expect_sha256=hashlib.sha256(modified).hexdigest())
    assert calls == ["show"]
    assert path.read_bytes() == modified and not (path.parent / "default.target.wants").exists()


@pytest.mark.parametrize("absolute", [False, True])
def test_boot_preserves_the_qualified_nondefault_configuration_path(
    deployed: tuple[Path, Path, bytes, list[str]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, absolute: bool,
) -> None:
    root, _, _, _ = deployed
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    monkeypatch.chdir(invocation)
    relative = Path("config directory/settings.json")
    expected = invocation / relative
    monkeypatch.setenv(config.CONFIG_ENV, str(expected if absolute else relative))
    body = boot.enroll(dry_run=True, expect_sha256=None)
    assignment = next(line.partition("=")[2] for line in body.splitlines() if "AGENT_VAULT_CONFIG=" in line)
    key, _, value = shlex.split(assignment)[0].partition("=")
    assert key == config.CONFIG_ENV and value == str(expected)
    monkeypatch.chdir(root)
    monkeypatch.setenv(key, value)
    calls: list[list[str]] = []
    monkeypatch.setattr(boot, "require_selected_slot", lambda: None)
    monkeypatch.setattr(os, "execv", lambda _executable, args: calls.append(args))
    boot.serve(source="/example/config", native_default=True)
    assert config._global_config_path() == expected
    assert calls[0][-3:] == ["--configuration-root", "/example/config", "--native-default-owner"]


def test_short_vault_publication_qualifies_its_exact_launcher_and_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps/agent-vault"
    slot = root / "versions" / short_runtime_name("1.2+fixture")
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n")
    (slot / "application.json").write_text(json.dumps({
        "name": "agent-vault", "commands": ["agent-vault"],
        "root_environment": "AGENT_VAULT_HOME", "default_directory": ".agent-vault",
    }))
    repo = Path(__file__).resolve().parents[3]
    renderer = slot / "runtime_application_binstubs.py"
    shutil.copyfile(repo / "libs/installer-engine/runtime_application_binstubs.py", renderer)
    reader = slot / ".runtime-bootstrap/_short_runtime_slot.py"
    reader.parent.mkdir()
    shutil.copyfile(repo / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py", reader)
    generate = runpy.run_path(str(renderer))["global_binstubs"]
    bootstrap = Path(sys.executable).resolve(strict=True)
    monkeypatch.setattr(sys, "_base_executable", str(bootstrap), raising=False)
    publication = generate(
        "agent-vault", "AGENT_VAULT_HOME", ".agent-vault", root=root,
        short_selector=(bootstrap, reader.read_text()),
    )
    launcher = tmp_path / ".local/bin/agent-vault"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(publication[launcher.name])
    launcher.chmod(0o700)
    selector = launcher.with_name("agent-vault-select-slot.py")
    selector.write_text(publication[selector.name])
    for owner_file in (slot / "application.json", renderer, reader, selector):
        owner_file.chmod(0o644)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(config, "home_dir", lambda: root)
    monkeypatch.setattr(boot, "require_selected_slot", lambda: None)
    check_directory = boot._directory
    monkeypatch.setattr(boot, "_directory", lambda _path: None)
    assert boot._selected(tmp_path) == (root, launcher)
    selector.write_text("not the published reader\n")
    with pytest.raises(ValueError, match="does not match the selected application"):
        boot._selected(tmp_path)
    selector.write_text(publication[selector.name])
    launcher.parent.chmod(0o775)
    monkeypatch.setattr(
        boot, "_directory", lambda path: check_directory(path) if path == launcher.parent else None,
    )
    with pytest.raises(ValueError, match="not account controlled"):
        boot._selected(tmp_path)


def test_cli_routes_preview_and_boot_entrypoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, object]] = []

    def preview(**kwargs: object) -> str:
        calls.append(kwargs)
        return "preview\n"

    def refuse_start(**kwargs: object) -> None:
        calls.append(kwargs)
        raise ValueError("fixture startup refused")

    monkeypatch.setattr(boot, "enroll", preview)
    monkeypatch.setattr(boot, "serve", refuse_start)
    assert cli._main(["enroll-boot", "--dry-run", "--expect-sha256", "fixture"]) == 0
    assert capsys.readouterr().out == "preview\n"
    assert cli._main(["__serve-boot", "--source", "/example/config", "--native-default-owner"]) == 1
    assert "Vault boot startup refused: fixture startup refused" in capsys.readouterr().err
    assert calls == [
        {"dry_run": True, "expect_sha256": "fixture"},
        {"source": "/example/config", "native_default": True},
    ]


def test_cli_reports_native_timeout_as_an_enrollment_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def stalled(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired("systemctl", 30)

    monkeypatch.setattr(boot, "run_caller_owned", stalled)
    monkeypatch.setattr(boot, "enroll", lambda **_kw: boot._native("systemctl", "--user", "show"))
    assert cli._main(["enroll-boot", "--dry-run"]) == 1
    assert "Vault boot enrollment refused: systemctl --user show exceeded its 30-second deadline" in capsys.readouterr().err
