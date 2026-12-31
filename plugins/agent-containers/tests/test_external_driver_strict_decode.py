"""Regression test: ExternalDriver breakaway path keeps strict UTF-8 protocol decoding."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_containers.config import FleetConfig
from agent_containers.external_driver import DriverSpec, ExternalDriver
from agent_containers.runtime_drivers import DriverError
from agent_procutil import owned_process


def test_external_driver_breakaway_passes_strict_errors_and_rejects_malformed_utf8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ExternalDriver._run(allow_breakaway=True) must pass errors='strict' to
    run_installation_owned so malformed UTF-8 inside JSON strings still fails
    as protocol_error rather than being silently replaced into valid JSON."""
    observed_errors: list[object] = []
    real_run = owned_process.run_installation_owned

    def spy_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        observed_errors.append(kwargs.get("errors"))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(owned_process, "run_installation_owned", spy_run)

    # Emit a JSON-like object whose quoted string value contains raw invalid
    # UTF-8 bytes; under errors='replace' this would parse as valid JSON!
    driver_script = tmp_path / "bad_utf8_driver.py"
    driver_script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'{\"protocolVersion\":1,\"ok\":true,\"note\":\"\\xa1\\xff\"}\\n')\n",
        encoding="utf-8",
    )
    fleet = FleetConfig(
        driver="bad-utf8",
        workspace_folder="/workspaces/example",
        exec_user="vscode",
        relay_enabled=False,
    )
    spec = DriverSpec(
        name="bad-utf8",
        command=(sys.executable, "-I", str(driver_script)),
        source="PATH",
    )
    driver = ExternalDriver(spec, "test-fleet", fleet)
    with pytest.raises(DriverError) as caught:
        driver.call("start", {"member": "m1"}, allow_breakaway=True)
    assert observed_errors == ["strict"]
    assert caught.value.code == "protocol_error"
    assert "not valid UTF-8" in str(caught.value)
