"""Regression tests for durable ``builtin:<transport>`` fragment metadata refs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_ssh import fragment_registry, ssh_profile
from agent_ssh.__main__ import main


def _no_syntax_error(_path: Path, _aliases: tuple[str, ...]) -> None:
    return None


def _make_snapshot(root: Path, version: str, transport: str, module_data: dict[str, Any]) -> Path:
    snap = root / "snapshots" / version
    (snap / "transports" / transport).mkdir(parents=True)
    (snap / "plugin.json").write_text(
        json.dumps({"name": "agent-ssh", "version": version}),
        encoding="utf-8",
    )
    (snap / "transports" / transport / "module.yaml").write_text(
        yaml.safe_dump(module_data),
        encoding="utf-8",
    )
    return snap


def _wsl_fixture(tmp_path: Path) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    module_data: dict[str, Any] = {
        "module": "wsl",
        "kind": "transport",
        "proxy_command": "wsl.exe -d {distro} -u {user} exec nc 127.0.0.1 {port}",
        "produces": {"ssh_profile": True, "keyed_by": "machine-name"},
        "inbound_ports": "none",
    }
    registry_data: dict[str, Any] = {
        "transport": "wsl",
        "topology": "per-machine",
        "machines": [
            {
                "name": "local-wsl",
                "port": 2200,
                "user": "dev",
                "distro": "Ubuntu",
            }
        ],
    }
    registry_path = tmp_path / "wsl-registry.yaml"
    registry_path.write_text(yaml.safe_dump(registry_data), encoding="utf-8")
    return registry_path, registry_data, module_data


def test_builtin_transport_module_normalizes_and_survives_snapshot_prune(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_path, _, module_data = _wsl_fixture(tmp_path)
    old_snap = _make_snapshot(tmp_path, "0.1.0-dev1", "wsl", module_data)
    new_snap = _make_snapshot(tmp_path, "0.1.0-dev2", "wsl", module_data)

    config_d = tmp_path / "config.d"
    ssh_config = tmp_path / "config"
    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", _no_syntax_error)
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(old_snap))

    rc = main(
        [
            "emit-profile",
            str(registry_path),
            "--module",
            str(old_snap / "transports" / "wsl" / "module.yaml"),
            "--config-d",
            str(config_d),
            "--ssh-config",
            str(ssh_config),
        ]
    )
    assert rc == 0
    fragment = config_d / "50-agent-ssh-wsl.conf"
    text = fragment.read_text(encoding="utf-8")
    assert '"module":"builtin:wsl"' in text
    assert "0.1.0-dev1" not in text

    # Upgrade active payload and prune the old snapshot completely.
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(new_snap))
    shutil.rmtree(old_snap)

    report = fragment_registry.scan_fragment_registry(
        config_d,
        syntax_check=_no_syntax_error,
    )
    assert list(report.entries) == [str(fragment)]
    assert report.findings == ()
    assert report.permits_probe("local-wsl") is True
    meta = report.entries[str(fragment)].metadata
    assert meta is not None
    assert meta.module == "builtin:wsl"

    # Direct CLI --module builtin:wsl produces identical output.
    rc2 = main(
        [
            "emit-profile",
            str(registry_path),
            "--module",
            "builtin:wsl",
            "--config-d",
            str(config_d),
            "--ssh-config",
            str(ssh_config),
        ]
    )
    assert rc2 == 0
    assert fragment.read_text(encoding="utf-8") == text


def test_pre_change_fragment_with_absolute_builtin_path_remains_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_path, registry_data, module_data = _wsl_fixture(tmp_path)
    snap = _make_snapshot(tmp_path, "0.1.0-dev1", "wsl", module_data)
    abs_module = (snap / "transports" / "wsl" / "module.yaml").resolve(strict=True)

    config_d = tmp_path / "config.d"
    config_d.mkdir()
    fragment = config_d / "50-agent-ssh-wsl.conf"
    # Render a pre-change schema-v1 fragment stamped with the literal absolute path.
    legacy_text = ssh_profile.render_fragment(
        registry_data,
        module_data,
        registry_path=registry_path.resolve(strict=True),
        module_path=abs_module,
        normalize_module=False,
    )
    assert '"module":"builtin:wsl"' not in legacy_text
    assert "0.1.0-dev1" in legacy_text
    fragment.write_text(legacy_text, encoding="utf-8")

    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(snap))
    report = fragment_registry.scan_fragment_registry(
        config_d,
        syntax_check=_no_syntax_error,
    )
    assert list(report.entries) == [str(fragment)]
    assert report.findings == ()
    assert report.permits_probe("local-wsl") is True

    # Targeted publication against that pre-change fragment also validates cleanly.
    ssh_profile.validate_publication_predecessor(
        registry_data,
        module_data,
        target_frag=fragment.resolve(strict=True),
        registry_path=registry_path.resolve(strict=True),
        module_path=abs_module,
        target="local-wsl",
        previous_registry=registry_path.resolve(strict=True),
    )


def test_emit_profile_dry_run_accepts_filesystem_and_builtin_module_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry_path, _, module_data = _wsl_fixture(tmp_path)
    snap = _make_snapshot(tmp_path, "0.1.0-dev1", "wsl", module_data)
    config_d = tmp_path / "config.d"
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(snap))

    for module_arg in (
        str(snap / "transports" / "wsl" / "module.yaml"),
        "builtin:wsl",
    ):
        rc = main(
            [
                "emit-profile",
                str(registry_path),
                "--module",
                module_arg,
                "--config-d",
                str(config_d),
                "--dry-run",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["action"] == "agent-ssh emit-profile"
        assert payload["steps"][0]["transport"] == "wsl"
        assert payload["steps"][0]["hosts"] == 1
    assert not config_d.exists()


def test_builtin_module_ref_mismatch_and_traversal_fail_closed(
    tmp_path: Path,
) -> None:
    registry_path, registry_data, module_data = _wsl_fixture(tmp_path)
    module_path = tmp_path / "module.yaml"
    module_path.write_text(yaml.safe_dump(module_data), encoding="utf-8")

    config_d = tmp_path / "config.d"
    config_d.mkdir()
    fragment = config_d / "50-agent-ssh-wsl.conf"
    base_text = ssh_profile.render_fragment(
        registry_data,
        module_data,
        registry_path=registry_path.resolve(strict=True),
        module_path=module_path.resolve(strict=True),
    )

    fragment.write_text(
        base_text.replace(
            json.dumps(str(module_path.resolve(strict=True))),
            '"builtin:direct"',
        ),
        encoding="utf-8",
    )
    report = fragment_registry.scan_fragment_registry(
        config_d,
        syntax_check=_no_syntax_error,
    )
    assert report.entries == {}
    assert report.findings[0].reason == "identity-mismatch"

    fragment.write_text(
        base_text.replace(
            json.dumps(str(module_path.resolve(strict=True))),
            '"builtin:../evil"',
        ),
        encoding="utf-8",
    )
    report2 = fragment_registry.scan_fragment_registry(
        config_d,
        syntax_check=_no_syntax_error,
    )
    assert report2.entries == {}
    assert report2.findings[0].reason == "invalid-entry"


def test_external_provider_module_succeeds_without_active_agent_ssh_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ext_root = tmp_path / "external-provider"
    ext_module_dir = ext_root / "transports" / "custom"
    ext_module_dir.mkdir(parents=True)
    ext_module_path = ext_module_dir / "module.yaml"
    module_data: dict[str, Any] = {
        "module": "custom",
        "kind": "transport",
        "proxy_command": "custom-proxy {hostname}",
        "produces": {"ssh_profile": True, "keyed_by": "machine-name"},
        "inbound_ports": "none",
    }
    ext_module_path.write_text(yaml.safe_dump(module_data), encoding="utf-8")
    registry_path = tmp_path / "custom-registry.yaml"
    registry_path.write_text(
        yaml.safe_dump(
            {
                "transport": "custom",
                "topology": "per-machine",
                "machines": [{"name": "ext-box", "hostname": "ext.example"}],
            }
        ),
        encoding="utf-8",
    )

    from agent_ssh import host_restore

    def _missing_payload() -> Path:
        raise RuntimeError("cannot resolve the active agent-ssh payload")

    monkeypatch.setattr(host_restore, "payload_root", _missing_payload)
    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", _no_syntax_error)

    config_d = tmp_path / "config.d"
    ssh_config = tmp_path / "config"
    rc = main(
        [
            "emit-profile",
            str(registry_path),
            "--module",
            str(ext_module_path),
            "--config-d",
            str(config_d),
            "--ssh-config",
            str(ssh_config),
        ]
    )
    assert rc == 0
    fragment = config_d / "50-agent-ssh-custom.conf"
    assert json.dumps(str(ext_module_path.resolve(strict=True))) in fragment.read_text(
        encoding="utf-8"
    )


def test_unresolvable_payload_yields_per_entry_indeterminate_without_crashing_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_path, _, module_data = _wsl_fixture(tmp_path)
    snap = _make_snapshot(tmp_path, "0.1.0-dev1", "wsl", module_data)
    ext_module_path = tmp_path / "ext-module.yaml"
    ext_module_path.write_text(
        yaml.safe_dump(
            {
                "module": "custom",
                "kind": "transport",
                "proxy_command": "custom-proxy {hostname}",
                "produces": {"ssh_profile": True, "keyed_by": "machine-name"},
                "inbound_ports": "none",
            }
        ),
        encoding="utf-8",
    )
    ext_registry_path = tmp_path / "ext-registry.yaml"
    ext_registry_path.write_text(
        yaml.safe_dump(
            {
                "transport": "custom",
                "topology": "per-machine",
                "machines": [{"name": "ext-box", "hostname": "ext.example"}],
            }
        ),
        encoding="utf-8",
    )

    config_d = tmp_path / "config.d"
    ssh_config = tmp_path / "config"
    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", _no_syntax_error)
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(snap))

    assert (
        main(
            [
                "emit-profile",
                str(registry_path),
                "--module",
                "builtin:wsl",
                "--config-d",
                str(config_d),
                "--ssh-config",
                str(ssh_config),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "emit-profile",
                str(ext_registry_path),
                "--module",
                str(ext_module_path),
                "--config-d",
                str(config_d),
                "--ssh-config",
                str(ssh_config),
            ]
        )
        == 0
    )

    baseline = fragment_registry.scan_fragment_registry(
        config_d,
        syntax_check=_no_syntax_error,
    )
    assert len(baseline.entries) == 2

    from agent_ssh import host_restore

    def _missing_payload() -> Path:
        raise RuntimeError("cannot resolve the active agent-ssh payload")

    monkeypatch.setattr(host_restore, "payload_root", _missing_payload)

    # Fresh scan: builtin fragment is indeterminate, external fragment still active.
    fresh = fragment_registry.scan_fragment_registry(
        config_d,
        syntax_check=_no_syntax_error,
    )
    assert list(fresh.entries) == [str(config_d / "50-agent-ssh-custom.conf")]
    assert fresh.permits_probe("ext-box") is True
    assert fresh.permits_probe("local-wsl") is False
    assert any(
        f.reason == "entry-indeterminate" and f.target == "builtin:wsl"
        for f in fresh.findings
    )

    # Stateful scan with unchanged previous entries retains the last-known fragment.
    retained = fragment_registry.scan_fragment_registry(
        config_d,
        previous=baseline.entries,
        syntax_check=_no_syntax_error,
    )
    assert str(config_d / "50-agent-ssh-wsl.conf") in retained.entries
    assert str(config_d / "50-agent-ssh-custom.conf") in retained.entries
    assert any(
        f.reason == "entry-indeterminate" and f.target == "builtin:wsl"
        for f in retained.findings
    )


def test_compatibility_ssh_profile_main_supports_builtin_module_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry_path, _, module_data = _wsl_fixture(tmp_path)
    snap = _make_snapshot(tmp_path, "0.1.0-dev1", "wsl", module_data)
    config_d = tmp_path / "config.d"
    ssh_config = tmp_path / "config"
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(snap))
    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", _no_syntax_error)

    rc_print = ssh_profile.main(
        [
            str(registry_path),
            "--module",
            "builtin:wsl",
            "--print",
        ]
    )
    assert rc_print == 0
    printed = capsys.readouterr().out
    assert '"module":"builtin:wsl"' in printed

    rc_write = ssh_profile.main(
        [
            str(registry_path),
            "--module",
            "builtin:wsl",
            "--config-d",
            str(config_d),
            "--ssh-config",
            str(ssh_config),
        ]
    )
    assert rc_write == 0
    assert (config_d / "50-agent-ssh-wsl.conf").read_text(encoding="utf-8") == printed


def test_builtin_module_cli_returns_controlled_error_when_payload_unresolvable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_path, _, _ = _wsl_fixture(tmp_path)
    from agent_ssh import host_restore

    def _missing_payload() -> Path:
        raise RuntimeError("cannot resolve the active agent-ssh payload")

    monkeypatch.setattr(host_restore, "payload_root", _missing_payload)
    config_d = tmp_path / "config.d"

    assert (
        main(
            [
                "emit-profile",
                str(registry_path),
                "--module",
                "builtin:wsl",
                "--config-d",
                str(config_d),
            ]
        )
        == 2
    )
    assert (
        main(
            [
                "emit-profile",
                str(registry_path),
                "--module",
                "builtin:wsl",
                "--config-d",
                str(config_d),
                "--dry-run",
            ]
        )
        == 2
    )
    assert (
        ssh_profile.main(
            [
                str(registry_path),
                "--module",
                "builtin:wsl",
                "--print",
            ]
        )
        == 2
    )


def test_external_provider_under_copilot_plugin_root_is_not_normalized_as_builtin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ext_root = tmp_path / "external-provider"
    ext_module_dir = ext_root / "transports" / "custom"
    ext_module_dir.mkdir(parents=True)
    (ext_root / "plugin.json").write_text(
        json.dumps({"name": "external-provider", "version": "1.0.0"}),
        encoding="utf-8",
    )
    ext_module_path = ext_module_dir / "module.yaml"
    ext_module_path.write_text(
        yaml.safe_dump(
            {
                "module": "custom",
                "kind": "transport",
                "proxy_command": "custom-proxy {hostname}",
                "produces": {"ssh_profile": True, "keyed_by": "machine-name"},
                "inbound_ports": "none",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_SSH_PAYLOAD_ROOT", raising=False)
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", str(ext_root))
    assert ssh_profile.normalize_module_reference(
        ext_module_path.resolve(strict=True),
        transport="custom",
    ) == str(ext_module_path.resolve(strict=True))
