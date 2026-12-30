from __future__ import annotations

import hashlib
import json
import os
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_procutil import _short_runtime_slot
from agent_procutil._short_runtime_slot import short_runtime_name
from agent_vault import boot_enrollment as boot
from agent_vault import cli, config, configuration, source_start
from agent_vault._peer_launch import _vault_service_suffix

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux user systemd enrollment")
_real_boot_entry = boot._boot_entry
_DISTRO_POLICY = Path("/usr/lib/systemd/user/service.d/10-timeout-abort.conf")
_POLICY_BYTES = b"# Distribution policy\n[Service]\nTimeoutStopFailureMode=abort\n"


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
    monkeypatch.setattr(boot, "_boot_entry", lambda _root, _previous=None: (Path(sys.executable).resolve(), b"# fixture boot\n"))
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


def _with_policy(
    monkeypatch: pytest.MonkeyPatch, *, legacy: str = "", selected: str = "",
    content: bytes = _POLICY_BYTES, owner_verifies: bool = True,
) -> None:
    native, read = boot._native, boot._read

    def observe(*args: str) -> str:
        result = native(*args)
        if args[2] != "show" or "LoadState=loaded" not in result:
            return result
        drop_ins = legacy if args[-1] == boot.UNIT else selected
        return result.replace("DropInPaths=\n", f"DropInPaths={drop_ins}\n")

    def read_policy(path: Path, *, owner: int | None = None) -> bytes:
        if path == _DISTRO_POLICY:
            assert owner == 0
            if not owner_verifies:
                raise ValueError("Unverified distributor file")
            return content
        return read(path)

    monkeypatch.setattr(boot, "_native", observe)
    monkeypatch.setattr(boot, "_read", read_policy)
    monkeypatch.setattr(boot, "_directory", lambda path, **options: None)


@pytest.mark.parametrize("legacy_policy", [False, True])
def test_distribution_policy_preserves_exact_disabled_legacy_and_selected_unit(
    deployed: tuple[Path, Path, bytes, list[str]], monkeypatch: pytest.MonkeyPatch, legacy_policy: bool,
) -> None:
    root, legacy, original, calls = deployed
    _with_policy(monkeypatch, legacy=str(_DISTRO_POLICY) if legacy_policy else "", selected=str(_DISTRO_POLICY))
    expected = hashlib.sha256(original).hexdigest()
    preview = boot.enroll(dry_run=True, expect_sha256=None)
    assert preview.startswith(f"Legacy unit SHA-256: {expected}\n")
    assert boot.enroll(dry_run=False, expect_sha256=expected).endswith("(no daemon restart).\n")
    unit = legacy.with_name(f"agent-vault-{_vault_service_suffix(str(root))}.service")
    assert unit.read_text() == preview.split("\n", 1)[1]
    assert legacy.read_bytes() == original
    assert set(calls) == {"show", "verify", "daemon-reload", "enable"}
    calls.clear()
    assert boot.enroll(dry_run=True, expect_sha256=None) == preview
    assert set(calls) == {"show"}


@pytest.mark.parametrize(
    ("listed", "content", "owner_verifies"),
    [
        (str(_DISTRO_POLICY), _POLICY_BYTES + b"ExecStart=/foreign\n", True),
        (str(_DISTRO_POLICY), _POLICY_BYTES, False),
        (f"{_DISTRO_POLICY} /etc/systemd/user/agent-vault.service.d/override.conf", _POLICY_BYTES, True),
        ("/etc/systemd/user/service.d/10-timeout-abort.conf", _POLICY_BYTES, True),
    ],
)
def test_foreign_legacy_policy_does_not_publish_a_unit(
    deployed: tuple[Path, Path, bytes, list[str]], monkeypatch: pytest.MonkeyPatch,
    listed: str, content: bytes, owner_verifies: bool,
) -> None:
    root, legacy, original, calls = deployed
    _with_policy(monkeypatch, legacy=listed, content=content, owner_verifies=owner_verifies)
    with pytest.raises(ValueError, match="disabled and unambiguous"):
        boot.enroll(dry_run=False, expect_sha256=hashlib.sha256(original).hexdigest())
    assert calls == ["show"]
    assert not (root / boot.BOOT_SCRIPT).exists()
    assert legacy.read_bytes() == original


@pytest.mark.parametrize(("uid", "mode", "accepted"), [(0, 0o644, True), (1001, 0o644, False), (0, 0o664, False)])
def test_distribution_policy_requires_a_root_owned_nonwritable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uid: int, mode: int, accepted: bool,
) -> None:
    policy = tmp_path / "10-timeout-abort.conf"
    policy.write_bytes(_POLICY_BYTES)
    monkeypatch.setattr(boot, "_DISTRO_STOP_POLICY", policy)
    monkeypatch.setattr(boot, "_directory", lambda path, **options: None)
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(
        st_uid=uid, st_mode=stat.S_IFREG | mode, st_size=len(_POLICY_BYTES),
    ))
    assert boot._supported_drop_ins(str(policy)) is accepted


def test_refuses_success_if_a_foreign_drop_in_appears_during_enablement(
    deployed: tuple[Path, Path, bytes, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, legacy, original, calls = deployed
    native = boot._native

    def observe(*args: str) -> str:
        result = native(*args)
        if args[2] == "show" and args[-1] != boot.UNIT and "enable" in calls:
            return result.replace("DropInPaths=\n", "DropInPaths=/etc/systemd/user/override.conf\n")
        return result

    monkeypatch.setattr(boot, "_native", observe)
    with pytest.raises(ValueError, match="not verified in default.target"):
        boot.enroll(dry_run=False, expect_sha256=hashlib.sha256(original).hexdigest())
    assert set(calls) == {"show", "verify", "daemon-reload", "enable"}
    assert legacy.read_bytes() == original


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


def test_enrollment_keeps_the_original_external_python_across_selection_changes(
    deployed: tuple[Path, Path, bytes, list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, legacy, _, calls = deployed
    legacy.unlink()
    monkeypatch.setattr(boot, "_boot_entry", _real_boot_entry)
    repo = Path(__file__).resolve().parents[3]
    renderer = repo / "libs/installer-engine/runtime_application_binstubs.py"
    reader = tmp_path / "_short_runtime_slot.py"
    shutil.copyfile(repo / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py", reader)
    reader.chmod(0o600)
    monkeypatch.setattr(_short_runtime_slot, "__file__", str(reader))
    interpreter = Path(sys.executable).resolve()
    bases = [tmp_path / tag / "bin/python3" for tag in ("before", "after")]
    for base in bases:
        base.parent.mkdir(parents=True)
        shutil.copyfile(interpreter, base)
        base.chmod(0o700)

    def select_slot(label: str, base: Path) -> None:
        selected = root / "versions" / label
        selected.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(renderer, selected / renderer.name)
        (selected / renderer.name).chmod(0o600)
        monkeypatch.setattr(sys, "prefix", str(selected / ".venv"))
        monkeypatch.setattr(sys, "_base_executable", str(base), raising=False)

    name = f"agent-vault-{_vault_service_suffix(str(root))}.service"
    unit = legacy.with_name(name)
    entry = root / boot.BOOT_SCRIPT
    select_slot("1.0", bases[0])
    boot.enroll(dry_run=False, expect_sha256=None)
    original = unit.read_bytes(), entry.read_bytes()
    assert str(bases[0]).encode() in original[0]
    for label, base in (("2.0", bases[1]), ("1.0", bases[0])):
        select_slot(label, base)
        calls.clear()
        boot.enroll(dry_run=False, expect_sha256=None)
        assert (unit.read_bytes(), entry.read_bytes()) == original
        assert set(calls) == {"show", "daemon-reload"}
    select_slot("2.0", bases[1])
    bases[0].write_bytes(b"replacement")
    calls.clear()
    with pytest.raises(ValueError, match="enrolled interpreter is unverified"):
        boot.enroll(dry_run=False, expect_sha256=None)
    assert not calls and (unit.read_bytes(), entry.read_bytes()) == original
    bases[0].unlink()
    bases[0].symlink_to(bases[0].name)
    with pytest.raises(ValueError, match="enrolled interpreter is unverified"):
        boot.enroll(dry_run=False, expect_sha256=None)
    assert not calls and (unit.read_bytes(), entry.read_bytes()) == original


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
    def status(args: Sequence[str]) -> tuple[int, str]:
        assert args[0] == "show" and selected.name in args and legacy.name in args
        return 0, "\n".join(
            f"Id={fragment.name}\nLoadState=loaded\nUnitFileState={state}\n"
            f"FragmentPath={fragment}\nNeedDaemonReload=no\nDropInPaths=\n"
            for fragment, state in ((selected, "enabled"), (legacy, "disabled"))
        )

    def vault_boot_row(bootstrap: Path) -> dict[str, str]:
        summary = autostart.inspect(
            tmp_path, systemctl=status, read_unit=lambda fragment, _limit: fragment.read_bytes(),
            vault_bootstrap=bootstrap,
        )
        return dict(next(row for row in summary["units"] if row["role"] == "agent-vault"))

    assert vault_boot_row(root.with_name("other-app"))["state"] == "launcher-unverified"
    vault_row = vault_boot_row(Path(sys.executable).resolve())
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
    assert config._global_config_path() == expected
    command = next(line.removeprefix("ExecStart=") for line in body.splitlines() if line.startswith("ExecStart="))
    assert shlex.split(command)[-3:] == ["--configuration-root", "/example/config", "--native-default-owner"]


def test_short_vault_publication_qualifies_its_exact_launcher_and_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps/agent-vault"
    version = "1.2+fixture"
    slot = root / "versions" / short_runtime_name(version)
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n")
    (root / "current-version").write_text(version + "\n")
    (slot / ".runtime-slot-ownership.json").write_text(json.dumps({
        "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
        "runtime": {"version": version, "root": str(slot)},
    }))
    (slot / "application.json").write_text(json.dumps({
        "name": "agent-vault", "commands": ["agent-vault"],
        "root_environment": "AGENT_VAULT_HOME", "default_directory": ".agent-vault",
    }))
    repo = Path(__file__).resolve().parents[3]
    renderer = slot / "runtime_application_binstubs.py"
    shutil.copyfile(repo / "libs/installer-engine/runtime_application_binstubs.py", renderer)
    reader = slot / ".runtime-bootstrap/_short_runtime_slot.py"
    shutil.copytree(repo / "libs/versioned-runtime", reader.parent, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(repo / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py", reader)
    marker = slot / ".install-complete.json"
    marker.write_text(json.dumps({"version": version, "completed_at": "fixture", "pid": 1}))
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
    monkeypatch.setattr(source_start, "__file__", str(prefix / "site-packages/agent_vault/source_start.py"))
    check_directory = boot._directory
    monkeypatch.setattr(boot, "_directory", lambda _path: None)
    assert boot._selected(tmp_path) == (root, launcher)
    marker.write_text(json.dumps({"version": "stale", "completed_at": "fixture", "pid": 1}))
    with pytest.raises(ValueError, match="requires canonical complete construction"):
        boot._selected(tmp_path)
    marker.write_text(json.dumps({"version": version, "completed_at": "fixture", "pid": 1}))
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


def test_stable_boot_follows_ordinary_rollback_and_compact_reapply(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[3]
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps/agent-vault"
    versions = root / "versions"
    versions.mkdir(parents=True)
    footprint = suite / "install-footprint"
    footprint.write_text("new\n")
    renderer = runpy.run_path(str(repo / "libs/installer-engine/runtime_application_binstubs.py"))
    reader = repo / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py"
    entry = root / boot.BOOT_SCRIPT
    entry.write_text(renderer["vault_foreground_boot"](reader.read_text()))
    marker = root / "current-version"

    def fixture_slot(version: str, label: str, short: bool) -> Path:
        slot = versions / (short_runtime_name(version) if short else version)
        slot.mkdir()
        if short:
            (slot / ".runtime-slot-ownership.json").write_text(json.dumps({
                "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
                "runtime": {"version": version, "root": str(slot)},
            }))
        (slot / "agent-vault.sh").write_text("#!/bin/sh\nexit 13\n")
        runtime = slot / ".runtime-bootstrap"
        shutil.copytree(repo / "libs/versioned-runtime", runtime, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(reader, runtime / reader.name)
        (slot / ".install-complete.json").write_text(json.dumps({
            "version": version, "completed_at": "fixture", "pid": 1, "payload_hash": "fixture",
        }))
        python = slot / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(
            f'#!/bin/sh\nprintf "%s\\n" {label} "$AGENT_VAULT_HOME" "$@"\n',
        )
        python.chmod(0o700)
        return slot

    old = fixture_slot("1.0", "retained", False)
    compact = fixture_slot("2.0", "current", True)
    arguments = ["--configuration-root", "/example/config", "--native-default-owner"]
    foreign = tmp_path / "rollback-runtime"
    foreign.mkdir()
    path_bindings = {
        config.SOCKET_ENV: root / "run/agent-vault.sock",
        config.PID_ENV: root / "run/agent-vault-service.pid",
        config.LOG_ENV: root / "logs/agent-vault-service.log",
    }
    environment = dict(os.environ)
    environment.update({key: str(foreign / path.name) for key, path in path_bindings.items()})
    unit = boot.render_unit(
        root, Path(sys.executable).resolve(), "/example/config", "/example/settings.json",
        unit="agent-vault-fixture.service", native_default=True,
    )
    for line in unit.splitlines():
        if line.startswith("Environment="):
            key, value = shlex.split(line.removeprefix("Environment="))[0].split("=", 1)
            environment[key] = value
        if line.startswith("UnsetEnvironment="):
            for key in line.removeprefix("UnsetEnvironment=").split():
                environment.pop(key, None)
    assert {key: environment[key] for key in path_bindings} == {
        key: str(path) for key, path in path_bindings.items()
    }

    def boot_result() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(entry), *arguments],
            capture_output=True, text=True, timeout=10, env=environment,
        )

    for version, label in [("2.0", "current"), ("1.0", "retained"), ("2.0", "current")]:
        marker.write_text(version + "\n")
        result = boot_result()
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            label, str(root), "-I", "-B", "-m", "agent_vault.service",
            "--foreground", "--persistent", *arguments,
        ]
    assert (root / "run").is_dir() and (root / "logs").is_dir()
    assert not list(foreign.iterdir())
    log = path_bindings[config.LOG_ENV]
    legacy_log = foreign / log.name
    legacy_log.write_text("retained log\n")
    legacy_log.chmod(0o600)
    for link in (log.symlink_to, lambda path: os.link(path, log)):
        link(legacy_log)
        refused = boot_result()
        assert refused.returncode == 1 and "owned ordinary log file" in refused.stderr
        assert legacy_log.read_text() == "retained log\n"
        log.unlink()
    log.write_text("selected log\n")
    log.chmod(0o600)
    assert boot_result().returncode == 0
    log.unlink()
    (root / "logs").rmdir()
    (root / "logs").symlink_to(foreign, target_is_directory=True)
    refused = boot_result()
    assert refused.returncode == 1 and "owned runtime state directories" in refused.stderr
    (root / "logs").unlink()
    (compact / ".install-complete.json").unlink()
    refused = boot_result()
    assert refused.returncode == 1 and "completed selected application" in refused.stderr
    marker.write_text("../1.0\n")
    refused = boot_result()
    assert refused.returncode == 1 and "Invalid current application version" in refused.stderr
    marker.write_text("1.0\n")
    footprint.write_text("legacy\n")
    refused = boot_result()
    assert refused.returncode == 1 and "selected application footprint" in refused.stderr
    assert old.is_dir() and compact.is_dir()


def test_cli_routes_preview(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, object]] = []

    def preview(**kwargs: object) -> str:
        calls.append(kwargs)
        return "preview\n"

    monkeypatch.setattr(boot, "enroll", preview)
    assert cli._main(["enroll-boot", "--dry-run", "--expect-sha256", "fixture"]) == 0
    assert capsys.readouterr().out == "preview\n"
    assert calls == [{"dry_run": True, "expect_sha256": "fixture"}]


def test_cli_reports_native_timeout_as_an_enrollment_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def stalled(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired("systemctl", 30)

    monkeypatch.setattr(boot, "run_caller_owned", stalled)
    monkeypatch.setattr(boot, "enroll", lambda **_kw: boot._native("systemctl", "--user", "show"))
    assert cli._main(["enroll-boot", "--dry-run"]) == 1
    assert "Vault boot enrollment refused: systemctl --user show exceeded its 30-second deadline" in capsys.readouterr().err
