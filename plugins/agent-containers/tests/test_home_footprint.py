"""Runtime home selection honors install-footprint so versioned launches find containers.yaml."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_containers import _invoke, config as config_mod


@pytest.mark.parametrize("selection", ("legacy", "new"))
def test_runtime_home_honors_install_footprint_selector_and_loads_fleet_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text(selection + "\n", encoding="ascii")
    expected_root = (
        suite / "apps" / "agent-containers" if selection == "new" else home / ".agent-containers"
    )
    expected_root.mkdir(parents=True)
    (expected_root / "containers.yaml").write_text(
        "schema_version: 2\n"
        "fleets:\n"
        "  sample-cli:\n"
        "    copilot_auth_mode: host-copilot\n"
        "    copilot_cli_account: example_user\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("AGENT_CONTAINERS_HOME", raising=False)
    monkeypatch.delenv("AGENT_CONTAINERS_CONFIG", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(config_mod, "_configuration_report", lambda: None)

    assert _invoke.runtime_root() == expected_root
    assert config_mod._runtime_home() == expected_root

    monkeypatch.setattr(config_mod, "RUNTIME_DIR", config_mod._runtime_home())
    empty_cwd = tmp_path / "empty-cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    loaded = config_mod.load_config()
    fleet = loaded.fleets["sample-cli"]
    assert loaded.copilot_cli_account_for(fleet) == "example_user"

    explicit = tmp_path / "explicit-home"
    monkeypatch.setenv("AGENT_CONTAINERS_HOME", str(explicit))
    assert _invoke.runtime_root() == explicit
    assert config_mod._runtime_home() == explicit
