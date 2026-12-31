"""Regression tests for discovering released ``fleet-manager:gateway-ssh`` driver."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from agent_ssh import driver
from agent_ssh.__main__ import main


def _write_fixture_registry(
    tmp_path: Path,
    *,
    plugin: str,
    module: str,
) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "domain-setup.py"
    script.write_text("import sys; raise SystemExit(0)\n", encoding="utf-8")
    machines_path = tmp_path / "machines.yaml"
    doc = {
        "machines": {
            "member-1": {
                "hostname": "member-1",
                "ssh": {
                    "driver": {"plugin": plugin, "module": module},
                    "inbound": {"domain": "gateway"},
                },
            }
        },
        "ssh_domains": {
            "gateway": {
                "members": ["member-1"],
                "setup": {
                    "apply": ["{python}", "domain-setup.py", "--apply"],
                },
            }
        },
    }
    machines_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return machines_path


@pytest.mark.parametrize(
    ("plugin", "module"),
    [
        ("fleet-manager", "gateway-ssh"),
        ("gateway-ssh", "topology"),
    ],
)
def test_agent_ssh_setup_plans_gateway_domain_without_harness_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plugin: str,
    module: str,
) -> None:
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(isolated_home / ".copilot"))
    # Run from an empty non-repo directory (no harness checkout or local marketplace).
    workdir = tmp_path / "empty-workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    machines_path = _write_fixture_registry(tmp_path / "registry", plugin=plugin, module=module)

    found = driver.find_module(driver.Driver(plugin, module), workdir, home=isolated_home)
    assert found.is_file()
    assert found.name == "module.yaml"

    rc = main(
        [
            "setup",
            "--machine",
            "member-1",
            "--machines",
            str(machines_path),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "agent-ssh.driver-result"
    assert payload["state"] == "planned"
    assert "domain-setup.py" in payload["detail"]


def test_disabled_explicit_gateway_ssh_plugin_does_not_silently_fallback_to_compat_alias(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    installed_root = home / ".copilot" / "installed-plugins" / "custom-market" / "gateway-ssh"
    mod = installed_root / "transports" / "topology" / "module.yaml"
    mod.parent.mkdir(parents=True)
    mod.write_text("module: topology\n", encoding="utf-8")
    (home / ".copilot" / "config.json").write_text(
        json.dumps(
            {
                "installedPlugins": [
                    {
                        "name": "gateway-ssh",
                        "marketplace": "custom-market",
                        "enabled": False,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(driver.DriverError, match="skipped disabled plugin"):
        driver.find_module(driver.Driver("gateway-ssh", "topology"), tmp_path, home=home)
