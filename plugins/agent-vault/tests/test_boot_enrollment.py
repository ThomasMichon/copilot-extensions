from __future__ import annotations

import hashlib
import json
import os
import runpy
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from agent_procutil._short_runtime_slot import short_runtime_name
from agent_vault import boot_enrollment as boot
from agent_vault import cli, config, configuration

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
        "Environment=AGENT_VAULT_INSTALLATION_ID=fixture\n"
        'Environment="AGENT_VAULT_CONFIG=/example/config/settings.json"\n'
        f'ExecStart=/bin/sh "{legacy}/bin/vault-service.sh" '
        f'"{legacy}/versions/release/bin/python" "{legacy}" '
        '--foreground --persistent --handoff-stdin --configuration-root "/example/config"\n'
        "Restart=on-failure\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
    ).encode()
    path.write_bytes(original)
    path.chmod(0o644)
    link = path.parent / "default.target.wants" / path.name
    link.parent.mkdir()
    link.symlink_to(path)
    calls: list[str] = []

    def native(*args: str) -> str:
        action = args[2]
        calls.append(action)
        if action == "show":
            directory = root if "selected application" in path.read_text() else legacy
            return (
                f"LoadState=loaded\nUnitFileState=enabled\nFragmentPath={path}\n"
                f"DropInPaths=\nWorkingDirectory={directory}\n"
            )
        if action == "verify":
            assert "AGENT_VAULT_PIPE" not in Path(args[-1]).read_text()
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


def test_legacy_replacement_requires_exact_preimage_and_never_restarts(
    deployed: tuple[Path, Path, bytes, list[str]],
) -> None:
    root, path, original, calls = deployed
    expected = hashlib.sha256(original).hexdigest()
    preview = boot.enroll(dry_run=True, expect_sha256=None)
    assert expected in preview and "AGENT_VAULT_PIPE" not in preview
    assert "--native-default-owner" in preview
    with pytest.raises(ValueError, match="exact SHA-256"):
        boot.enroll(dry_run=False, expect_sha256="changed")
    assert calls == ["show", "show"]
    assert path.read_bytes() == original
    calls.clear()
    assert "no daemon restart" in boot.enroll(dry_run=False, expect_sha256=expected)
    assert "AGENT_VAULT_PIPE" not in path.read_text()
    assert (root / "boot-unit-preimages" / f"{expected}.service").read_bytes() == original
    assert set(calls) == {"show", "verify", "daemon-reload"}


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
    root, path, original, calls = deployed
    modified = original.replace(b"[Service]\n", f"[Service]\n{override}\n".encode())
    path.write_bytes(modified)
    with pytest.raises(ValueError, match="not the historical owner"):
        boot.enroll(dry_run=False, expect_sha256=hashlib.sha256(modified).hexdigest())
    assert calls == ["show"]
    assert path.read_bytes() == modified and not (root / "boot-unit-preimages").exists()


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
    monkeypatch.setattr(boot, "_directory", lambda _path: None)
    assert boot._selected(tmp_path) == (root, launcher)
    selector.write_text("not the published reader\n")
    with pytest.raises(ValueError, match="does not match the selected application"):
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
