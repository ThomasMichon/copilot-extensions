"""Keep tests away from the host Copilot CLI login by default."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_host_copilot_login(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", str(tmp_path / "copilot-config.json"))
