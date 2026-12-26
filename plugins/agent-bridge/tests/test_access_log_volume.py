"""Per-request access lines are written only for debug runs.

They land in the daemon's native stdout capture (``agent-bridge.log``), which has
no retention yet (#8377). Live-session polling grew that file to gigabytes on a
busy host.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from agent_bridge import diagnostic_logs as logs


@pytest.mark.parametrize(("level", "expected"), [("info", False), ("debug", True)])
def test_start_writes_access_lines_only_at_debug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str, expected: bool,
) -> None:
    from agent_bridge import __main__ as core, config, service_start_cli, singleton, watchdog, winjob
    from agent_bridge.models import ServiceConfig

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(logs, "_last_handler", None)
    cfg = ServiceConfig(port=0, db_path=str(tmp_path / "startup.db"),
                        enable_credential_relay=False, log_level=level)
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    monkeypatch.setattr(config, "migrate_config", lambda value: value)
    monkeypatch.setattr(config, "write_default_config", lambda *_a: None)
    monkeypatch.setattr(config, "load_or_create_auth_token", lambda: "synthetic")
    monkeypatch.setattr(core, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(singleton.SingleInstance, "acquire", lambda _self: None)
    monkeypatch.setattr(singleton.SingleInstance, "release", lambda _self: None)
    monkeypatch.setattr(winjob, "setup_kill_on_close_job", lambda: None)
    monkeypatch.setattr(watchdog, "arm_serving_watchdog", lambda *_a, **_k: None)
    seen: list[dict[str, object]] = []

    def server_config(*_args: object, **kwargs: object) -> object:
        seen.append(kwargs)
        return object()

    class Server:
        def __init__(self, _config: object) -> None:
            pass

        def run(self, **_kwargs: object) -> None:
            pass

    monkeypatch.setattr(service_start_cli.uvicorn, "Config", server_config)
    monkeypatch.setattr(service_start_cli.uvicorn, "Server", Server)
    monkeypatch.setattr(logs, "configure_file_logging", lambda *_a: None)
    service_start_cli._cmd_start(argparse.Namespace(
        port=0, bind=None, idle_shutdown=None, passive=False,
    ))
    assert seen and seen[0]["access_log"] is expected
