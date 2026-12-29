from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

from agent_vault import boot_enrollment as boot
from agent_vault import cli, configuration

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
        "[Service]\n"
        f"WorkingDirectory={legacy}\n"
        "Environment=AGENT_VAULT_PIPE=legacy-windows-pipe\n"
        f'ExecStart=/bin/sh "{legacy}/bin/vault-service.sh" '
        f'"{legacy}/versions/release/bin/python" "{legacy}" '
        '--foreground --persistent --handoff-stdin --configuration-root "/example/config"\n'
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
    monkeypatch.setattr(
        configuration, "service_configuration_snapshot",
        lambda: {"root": "/example/config", "native_default_owner": "1"},
    )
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
