from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import modules
from agent_machines.manifest import ManifestError, RequirementPackage, load_package

from ._helpers import write_package


def _mod_package(
    tmp_path: Path,
    *,
    name: str = "acme/mods",
    plat: str = "linux",
    command: list[str] | None = None,
    dry_run_args: list[str] | None = None,
    gate: list[str] | None = None,
    mod_gate: list[str] | None = None,
) -> RequirementPackage:
    plat_block: dict[str, Any] = {"command": command or [sys.executable, "-c", "pass"]}
    if dry_run_args is not None:
        plat_block["dry_run_args"] = dry_run_args
    module: dict[str, Any] = {"name": "probe", plat: plat_block}
    if mod_gate is not None:
        module["gate"] = mod_gate
    data = {
        "schema_version": 1,
        "package": name,
        "gate": gate or ["*"],
        "manage": {},
        "modules": [module],
    }
    path = write_package(tmp_path / "acme", "mods.yaml", data)
    return load_package(path, source_repo="acme")


def test_parse_modules(tmp_path: Path) -> None:
    pkg = _mod_package(tmp_path)
    assert pkg.modules[0]["name"] == "probe"
    assert pkg.repo_root() == (tmp_path / "acme").resolve()


@pytest.mark.parametrize("schema_version", [1, 2, 3, 4])
@pytest.mark.parametrize("flag", [None, "true", "false", 0, 1, 1.0, [], {}])
def test_module_maintenance_safe_rejects_nonboolean(
    tmp_path: Path, schema_version: int, flag: Any
) -> None:
    data = {
        "schema_version": schema_version, "package": "example/modules", "manage": {},
        "modules": [{"name": "probe", "maintenance_safe": flag}],
    }
    with pytest.raises(ManifestError, match="maintenance_safe must be a boolean"):
        load_package(write_package(tmp_path / "example", "modules.yaml", data))


@pytest.mark.parametrize("flag", [False, True])
def test_module_maintenance_safe_accepts_boolean(tmp_path: Path, flag: bool) -> None:
    data = {
        "schema_version": 4, "package": "example/modules", "manage": {},
        "modules": [{"name": "probe", "maintenance_safe": flag}],
    }
    pkg = load_package(write_package(tmp_path / "example", "modules.yaml", data))
    assert pkg.modules[0]["maintenance_safe"] is flag


@pytest.mark.parametrize("plat", ["windows", "linux", "wsl"])
def test_maintenance_safe_preserves_module_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plat: str
) -> None:
    pkg = _mod_package(tmp_path, plat="linux")
    pkg.modules[0]["maintenance_safe"] = True
    called: list[tuple[Any, ...]] = []

    def _fake_run_module(*args: Any) -> modules.ModuleResult:
        called.append(args)
        return modules.ModuleResult(
            "probe", "acme", ran=True, dry_run=False, returncode=0,
        )

    monkeypatch.setattr(modules, "run_module", _fake_run_module)
    results = modules.run_modules(
        [pkg], "box-1", plat, dry_run=False, maintenance_safe=True,
    )
    assert len(results) == len(called) == (0 if plat == "windows" else 1)
    called.clear()
    pkg.modules[0]["gate"] = ["other"]
    assert modules.run_modules(
        [pkg], "box-1", plat, dry_run=False, maintenance_safe=True,
    ) == []
    assert called == []


def test_module_without_name_rejected(tmp_path: Path) -> None:
    data = {"schema_version": 1, "package": "a/x", "manage": {}, "modules": [{"linux": {}}]}
    path = write_package(tmp_path / "a", "m.yaml", data)
    with pytest.raises(ManifestError):
        load_package(path)


def test_resolve_modules_platform_and_gate(tmp_path: Path) -> None:
    pkg = _mod_package(tmp_path, plat="linux")
    assert len(modules.resolve_modules([pkg], "box-1", "linux")) == 1
    # No windows block -> not applicable on windows.
    assert modules.resolve_modules([pkg], "box-1", "windows") == []
    # Module gate excludes the machine.
    pkg2 = _mod_package(tmp_path, mod_gate=["other"])
    assert modules.resolve_modules([pkg2], "box-1", "linux") == []


def test_run_module_executes(tmp_path: Path) -> None:
    pkg = _mod_package(tmp_path, plat="linux", command=[sys.executable, "-c", "print('ok')"])
    result = modules.run_module(pkg, pkg.modules[0], "linux", dry_run=False)
    assert result.ran is True
    assert result.returncode == 0
    assert result.ok


def test_dry_run_skips_module_without_dry_args(tmp_path: Path) -> None:
    pkg = _mod_package(tmp_path, plat="linux")
    result = modules.run_module(pkg, pkg.modules[0], "linux", dry_run=True)
    assert result.ran is False
    assert "dry_run_args" in (result.skipped_reason or "")
    assert result.ok  # a safe skip is not a failure


def test_dry_run_runs_with_dry_args(tmp_path: Path) -> None:
    code = "import sys; sys.exit(0 if '--preview' in sys.argv else 1)"
    pkg = _mod_package(tmp_path, plat="linux", command=[sys.executable, "-c", code],
                       dry_run_args=["--preview"])
    result = modules.run_module(pkg, pkg.modules[0], "linux", dry_run=True)
    assert result.ran is True
    assert result.returncode == 0
    assert "--preview" in result.command


def test_missing_interpreter_is_skipped(tmp_path: Path) -> None:
    pkg = _mod_package(tmp_path, plat="linux", command=["definitely-not-a-real-binary-xyz"])
    result = modules.run_module(pkg, pkg.modules[0], "linux", dry_run=False)
    assert result.ran is False
    assert "not found" in (result.skipped_reason or "")


def test_nonzero_returncode_is_failure(tmp_path: Path) -> None:
    code = "import sys; sys.exit(3)"
    pkg = _mod_package(tmp_path, plat="linux", command=[sys.executable, "-c", code])
    result = modules.run_module(pkg, pkg.modules[0], "linux", dry_run=False)
    assert result.ran is True
    assert result.returncode == 3
    assert not result.ok


def test_non_utf8_module_output_does_not_crash(tmp_path: Path) -> None:
    # A module can emit non-UTF-8 bytes on stdout (wsl.exe UTF-16 banners,
    # em-dashes in a cp1252 console). The runner must decode leniently rather
    # than let a reader thread die with UnicodeDecodeError. See dotfiles #802.
    code = (
        "import sys; "
        "sys.stdout.buffer.write(b'ok \\xc4\\x80 tail'); "
        "sys.stdout.buffer.flush()"
    )
    pkg = _mod_package(tmp_path, plat="linux", command=[sys.executable, "-c", code])
    result = modules.run_module(pkg, pkg.modules[0], "linux", dry_run=False)
    assert result.ran is True
    assert result.returncode == 0
    assert result.ok
    assert "ok" in (result.stdout_tail or "")


def _provider_package(tmp_path: Path) -> RequirementPackage:
    data = {
        "schema_version": 3,
        "package": "acme/provider",
        "gate": ["*"],
        "manage": {},
        "modules": [
            {
                "name": "ssh-host",
                "invocation": {
                    "plugin": "agent-ssh@copilot-extensions",
                    "command": "agent-ssh",
                    "platforms": ["windows"],
                    "arguments": ["restore-host", "--transport", "dtssh"],
                    "dry_run_arguments": ["--dry-run"],
                    "apply_arguments": ["--apply"],
                },
            }
        ],
    }
    return load_package(
        write_package(tmp_path / "acme", "provider.yaml", data),
        source_repo="acme",
    )


@pytest.mark.parametrize("maintenance_safe", [False, True])
def test_payload_provider_invocation_uses_attributed_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maintenance_safe: bool
) -> None:
    pkg = _provider_package(tmp_path)
    pkg.modules[0]["maintenance_safe"] = True
    payload = tmp_path / "payload"
    shim = payload / "bin" / "agent-ssh.ps1"
    shim.parent.mkdir(parents=True)
    shim.write_text("", encoding="utf-8")
    (payload / "payload-invocation.json").write_text(
        '{"version": 1, "command": "agent-ssh"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        modules,
        "_active_plugins",
        lambda *_a, **_k: {
            "agent-ssh@copilot-extensions": SimpleNamespace(root=payload)
        },
    )
    monkeypatch.setattr(shutil, "which", lambda _name: "pwsh")
    captured: dict[str, Any] = {}

    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.update(command=command, kwargs=kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    environment_before = dict(os.environ)
    result = modules.run_modules(
        [pkg], "box-1", "windows", dry_run=True, maintenance_safe=maintenance_safe,
    )[0]

    assert result.ok
    assert result.command[-1] == "--dry-run"
    assert captured["kwargs"]["env"]["COPILOT_PLUGIN_ROOT"] == str(payload)
    assert str(shim) in captured["command"]
    assert dict(os.environ) == environment_before


def test_payload_provider_honors_commands_output_dir_and_cmd_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    payload = tmp_path / "payload"
    shim = payload / "bin" / "payload" / "agent-ssh.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("", encoding="utf-8")
    (payload / "payload-invocation.json").write_text(
        (
            '{"version": 1, "plugin": "agent-ssh", '
            '"commands": [{"command": "agent-ssh", "module": "agent_ssh", '
            '"purpose": "restore"}], "outputDir": "bin/payload", '
            '"windowsCatalogShim": "cmd"}'
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        modules,
        "_active_plugins",
        lambda *_a, **_k: {
            "agent-ssh@copilot-extensions": SimpleNamespace(root=payload)
        },
    )
    monkeypatch.setenv("COMSPEC", "cmd.exe")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="ok",
            stderr="",
        ),
    )

    result = modules.run_module(
        pkg,
        pkg.modules[0],
        "windows",
        dry_run=True,
    )

    assert result.command[:4] == ["cmd.exe", "/d", "/c", str(shim)]


def test_payload_provider_missing_is_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    monkeypatch.setattr(
        modules,
        "_active_plugins",
        lambda *_a, **_k: {},
    )

    result = modules.run_module(
        pkg,
        pkg.modules[0],
        "windows",
        dry_run=True,
    )

    assert result.returncode == 127
    assert not result.ok
    assert "required active plugin is unavailable" in result.stderr_tail


def _payload_plugin_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    global_enabled: bool | None,
    repo_enabled: bool | None,
) -> tuple[Path, dict[str, Any]]:
    home = tmp_path / "home"
    root = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-ssh"
    (root / "bin").mkdir(parents=True)
    (root / "plugin.json").write_text('{"name": "agent-ssh"}', encoding="utf-8")
    (root / "bin" / "agent-ssh.ps1").write_text("", encoding="utf-8")
    (root / "payload-invocation.json").write_text(
        '{"version": 1, "command": "agent-ssh"}', encoding="utf-8",
    )
    source = "agent-ssh@copilot-extensions"
    if global_enabled is not None:
        (home / ".copilot" / "settings.json").write_text(
            json.dumps({"enabledPlugins": {source: global_enabled}}), encoding="utf-8",
        )
    if repo_enabled is not None:
        settings = tmp_path / "acme" / ".github" / "copilot" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(
            json.dumps({"enabledPlugins": {source: repo_enabled}}), encoding="utf-8",
        )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(shutil, "which", lambda _name: "pwsh")
    captured: dict[str, Any] = {}

    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.update(command=command, kwargs=kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    return root.resolve(), captured


@pytest.mark.parametrize("global_enabled", [None, False])
def test_payload_provider_honors_package_repository_enablement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, global_enabled: bool | None
) -> None:
    pkg = _provider_package(tmp_path)
    root, captured = _payload_plugin_home(
        tmp_path, monkeypatch, global_enabled=global_enabled, repo_enabled=True,
    )

    result = modules.run_module(pkg, pkg.modules[0], "windows", dry_run=True)

    assert result.ok, result.stderr_tail
    assert captured["kwargs"]["env"]["COPILOT_PLUGIN_ROOT"] == str(root)


def test_payload_provider_repository_disable_overrides_global_enablement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    _payload_plugin_home(tmp_path, monkeypatch, global_enabled=True, repo_enabled=False)

    result = modules.run_module(pkg, pkg.modules[0], "windows", dry_run=True)

    assert result.returncode == 127
    assert "required active plugin is unavailable" in result.stderr_tail


def test_payload_provider_fails_closed_when_repository_settings_are_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    _root, captured = _payload_plugin_home(
        tmp_path, monkeypatch, global_enabled=True, repo_enabled=None,
    )
    settings = tmp_path / "acme" / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{not valid json", encoding="utf-8")

    result = modules.run_module(pkg, pkg.modules[0], "windows", dry_run=True)

    assert result.returncode == 127
    assert not result.ok
    assert "indeterminate" in result.stderr_tail
    assert captured == {}


def test_payload_provider_blocks_global_fallback_when_scoped_plugin_decision_is_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    _root, captured = _payload_plugin_home(
        tmp_path, monkeypatch, global_enabled=True, repo_enabled=None,
    )
    settings = tmp_path / "acme" / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    # Valid JSON enabling the plugin, but with an invalid marketplace source
    # definition so scoped.authority is COMPLETE while this plugin's decision
    # is INDETERMINATE.
    settings.write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {"source": "not-an-object"},
                },
                "enabledPlugins": {"agent-ssh@copilot-extensions": True},
            }
        ),
        encoding="utf-8",
    )

    result = modules.run_module(pkg, pkg.modules[0], "windows", dry_run=True)

    assert result.returncode == 127
    assert not result.ok
    assert "required active plugin is unavailable" in result.stderr_tail
    assert captured == {}


@pytest.mark.parametrize("installed_copy_present", [True, False])
def test_payload_provider_undeclared_global_plugin_preserves_registered_project_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed_copy_present: bool
) -> None:
    import plugin_activation
    from dropin_registry import EntryDecision, Finding, ScanAuthority

    pkg = _provider_package(tmp_path)
    installed_root = tmp_path / "installed-agent-ssh"
    project_root = tmp_path / "registered-project-agent-ssh"
    for root in (installed_root, project_root):
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "agent-ssh.ps1").write_text("", encoding="utf-8")
        (root / "payload-invocation.json").write_text(
            '{"version": 1, "command": "agent-ssh"}', encoding="utf-8",
        )
    source = "agent-ssh@copilot-extensions"

    def fake_resolve(*, project_root: Path | None = None, **_kwargs: Any) -> Any:
        if project_root is not None:
            installed_plugin: Any = SimpleNamespace(root=installed_root)
            missing_finding = Finding(
                registry="plugin-activation",
                entry=str(installed_root),
                status="inactive",
                reason="installed-root-missing",
            )
            decision: Any = (
                EntryDecision.active(installed_plugin)
                if installed_copy_present
                else EntryDecision.inactive(missing_finding)
            )
            return plugin_activation.ActivationReport(
                authority=ScanAuthority.COMPLETE,
                decisions={source: decision},
            )
        project_plugin: Any = SimpleNamespace(root=project_root_dir)
        project_decision: Any = EntryDecision.active(project_plugin)
        return plugin_activation.ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={source: project_decision},
        )

    project_root_dir = project_root
    monkeypatch.setattr(plugin_activation, "resolve_active_plugins", fake_resolve)
    monkeypatch.setattr(shutil, "which", lambda _name: "pwsh")
    captured: dict[str, Any] = {}

    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.update(command=command, kwargs=kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    result = modules.run_module(pkg, pkg.modules[0], "windows", dry_run=True)

    assert result.ok, result.stderr_tail
    assert captured["kwargs"]["env"]["COPILOT_PLUGIN_ROOT"] == str(project_root.resolve())


def test_payload_provider_repository_installed_payload_overrides_global_directory_marketplace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    installed_root, captured = _payload_plugin_home(
        tmp_path, monkeypatch, global_enabled=None, repo_enabled=True,
    )
    # Global settings point copilot-extensions at a local directory marketplace,
    # while the package repository enables the installed payload.
    global_market = tmp_path / "global-marketplace"
    global_plugin = global_market / "plugins" / "agent-ssh"
    (global_market / ".claude-plugin").mkdir(parents=True)
    (global_market / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "copilot-extensions",
                "plugins": [{"name": "agent-ssh", "source": "./plugins/agent-ssh"}],
            }
        ),
        encoding="utf-8",
    )
    (global_plugin / "bin").mkdir(parents=True)
    (global_plugin / "plugin.json").write_text('{"name": "agent-ssh"}', encoding="utf-8")
    (global_plugin / "bin" / "agent-ssh.ps1").write_text("", encoding="utf-8")
    (global_plugin / "payload-invocation.json").write_text(
        '{"version": 1, "command": "agent-ssh"}', encoding="utf-8",
    )
    (tmp_path / "home" / ".copilot" / "settings.json").write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {
                        "source": {"source": "directory", "path": str(global_market)},
                    }
                },
                "enabledPlugins": {"agent-ssh@copilot-extensions": True},
            }
        ),
        encoding="utf-8",
    )

    result = modules.run_module(pkg, pkg.modules[0], "windows", dry_run=True)

    assert result.ok, result.stderr_tail
    assert captured["kwargs"]["env"]["COPILOT_PLUGIN_ROOT"] == str(installed_root)
    assert str(installed_root / "bin" / "agent-ssh.ps1") in captured["command"]


def test_invalid_payload_provider_invocation_rejected(tmp_path: Path) -> None:
    data = {
        "schema_version": 3,
        "package": "acme/provider",
        "manage": {},
        "modules": [
            {
                "name": "ssh-host",
                "invocation": {
                    "plugin": "agent-ssh",
                    "command": "agent-ssh",
                },
            }
        ],
    }

    with pytest.raises(ManifestError, match="invocation requires"):
        load_package(write_package(tmp_path / "acme", "provider.yaml", data))


@pytest.mark.parametrize(
    "identity",
    ["@copilot-extensions", "agent-ssh@", "agent ssh@copilot-extensions"],
)
def test_invalid_payload_provider_plugin_identity_rejected(
    tmp_path: Path, identity: str
) -> None:
    data = {
        "schema_version": 3,
        "package": "acme/provider",
        "manage": {},
        "modules": [
            {
                "name": "ssh-host",
                "invocation": {
                    "plugin": identity,
                    "command": "agent-ssh",
                },
            }
        ],
    }

    with pytest.raises(ManifestError, match="invocation requires"):
        load_package(write_package(tmp_path / "acme", "provider.yaml", data))


def test_payload_provider_command_path_traversal_rejected(tmp_path: Path) -> None:
    data = {
        "schema_version": 3,
        "package": "acme/provider",
        "manage": {},
        "modules": [
            {
                "name": "ssh-host",
                "invocation": {
                    "plugin": "agent-ssh@copilot-extensions",
                    "command": "../agent-ssh",
                },
            }
        ],
    }

    with pytest.raises(ManifestError, match="invocation requires"):
        load_package(write_package(tmp_path / "acme", "provider.yaml", data))


def test_payload_provider_rejects_drive_relative_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _provider_package(tmp_path)
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "payload-invocation.json").write_text(
        '{"version": 1, "command": "agent-ssh", "outputDir": "C:escape"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        modules,
        "_active_plugins",
        lambda *_a, **_k: {
            "agent-ssh@copilot-extensions": SimpleNamespace(root=payload)
        },
    )

    result = modules.run_module(
        pkg,
        pkg.modules[0],
        "windows",
        dry_run=True,
    )

    assert result.returncode == 127
    assert "invalid payload outputDir" in result.stderr_tail
