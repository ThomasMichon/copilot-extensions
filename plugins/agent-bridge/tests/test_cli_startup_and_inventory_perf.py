"""Regression tests for lightweight CLI startup and non-blocking crawl dispatch (#16480)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.client import BridgeClient
from agent_bridge.client_config import read_yaml_mapping_fast as _read_yaml_mapping_fast
from agent_bridge.routes import worktree_inventory


def test_read_yaml_mapping_fast_handles_flat_and_nested_yaml(tmp_path: Path) -> None:
    flat = tmp_path / "auth.yaml"
    flat.write_text("# comment\ntoken: abc-123_XYZ\nport: 9280\nenabled: true\n", encoding="utf-8")
    assert _read_yaml_mapping_fast(flat) == {
        "token": "abc-123_XYZ",
        "port": 9280,
        "enabled": True,
    }

    quoted = tmp_path / "quoted.yaml"
    quoted.write_text("token: 'secret:with:colons'\nbind: \"127.0.0.1\"\nempty:\n", encoding="utf-8")
    assert _read_yaml_mapping_fast(quoted) == {
        "token": "secret:with:colons",
        "bind": "127.0.0.1",
        "empty": None,
    }

    nested = tmp_path / "nested.yaml"
    nested.write_text("port: 8420\nnested:\n  key: value\n", encoding="utf-8")
    assert _read_yaml_mapping_fast(nested) == {"port": 8420, "nested": {"key": "value"}}

    # Ambiguous YAML 1.1 scalars (hex, float, yes/no/on/off, dates, underscored ints) must match yaml.safe_load.
    import yaml

    ambiguous = tmp_path / "ambiguous.yaml"
    ambiguous.write_text(
        "port: 0x2440\nclient_timeout: 30.0\ntoken: yes\nflag: off\noctal: 0755\n"
        "underscored: 1_000\nneg_hex: -0x10\nday: 2026-12-15\nsexagesimal: 12:34\n",
        encoding="utf-8",
    )
    assert _read_yaml_mapping_fast(ambiguous) == yaml.safe_load(ambiguous.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "token",
    ["test-token-123", "9_test-token", "_test-token-123", "-test-token-123"],
)
def test_cli_list_startup_avoids_importing_server_and_pydantic_modules(
    tmp_path: Path, token: str,
) -> None:
    """Importing __main__ and constructing BridgeClient.from_config skips uvicorn/pydantic/yaml."""
    cfg_dir = tmp_path / "bridge-cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text("port: 9280\nbind: 127.0.0.1\nclient_timeout: 30\n", encoding="utf-8")
    (cfg_dir / "auth.yaml").write_text(f"token: {token}\n", encoding="utf-8")

    probe = (
        "import json, sys\n"
        "import agent_bridge.__main__ as m\n"
        "from agent_bridge.client import BridgeClient\n"
        "client = BridgeClient.from_config()\n"
        "parser = m._build_fast_read_parser('list')\n"
        "args = parser.parse_args(['list', '--all-projects', '--json'])\n"
        "forbidden = [mod for mod in ('uvicorn', 'pydantic', 'fastapi', 'starlette', 'yaml', 'credential_relay', 'click') if mod in sys.modules]\n"
        "print(json.dumps({'url': client._base, 'token': client._token, 'timeout': client._timeout, 'all_projects': args.all_projects, 'forbidden': forbidden}))\n"
    )
    env = {
        **dict(__import__("os").environ),
        "AGENT_BRIDGE_CONFIG_DIR": str(cfg_dir),
        "AGENT_BRIDGE_NO_ROUTING_TABLE": "1",
    }
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", probe],
        env=env, capture_output=True, text=True, timeout=30, check=True,
    )
    facts = json.loads(completed.stdout)
    assert facts["url"] == "http://127.0.0.1:9280"
    assert facts["token"] == token
    assert facts["timeout"] == 30
    assert facts["all_projects"] is True
    assert facts["forbidden"] == []


def test_from_config_honors_already_loaded_config_dir_monkeypatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.config as cfg_mod

    (tmp_path / "auth.yaml").write_text("token: monkey-tok\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "config_dir", lambda: tmp_path)
    monkeypatch.setenv("AGENT_BRIDGE_NO_ROUTING_TABLE", "1")
    client = BridgeClient.from_config()
    assert client._token == "monkey-tok"


def test_worktree_inventory_read_reuses_pre_resolved_prefix_without_reprobing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import session_lifecycle_cli

    monkeypatch.setattr(
        session_lifecycle_cli,
        "_agent_worktrees_launch_prefix",
        lambda **_: pytest.fail("pre-resolved prefix should not re-probe launch prefix"),
    )
    monkeypatch.setattr(
        session_lifecycle_cli,
        "_agent_worktrees_environment",
        lambda: pytest.fail("pre-resolved environment should not re-build environment"),
    )

    async def fake_read_posix(argv: list[str], *, timeout: float, env: dict[str, str]) -> tuple[str | None, str]:
        assert argv == ["aw-stub", "--project", "demo", "list", "--json", "--passive"]
        assert env == {"TEST": "1"}
        return '{"ok": true, "worktrees": []}', ""

    async def fake_spawn(*argv: Any, **kwargs: Any) -> tuple[Any, Any]:
        assert list(argv) == ["aw-stub", "--project", "demo", "list", "--json", "--passive"]
        assert kwargs["env"] == {"TEST": "1"}

        class _Proc:
            returncode = 0

            async def communicate(self) -> tuple[bytes, bytes]:
                return b'{"ok": true, "worktrees": []}', b""

        return _Proc(), SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(worktree_inventory, "_read_posix", fake_read_posix)
    monkeypatch.setattr(worktree_inventory, "spawn_in_kill_on_close_job", fake_spawn)

    stdout, stderr = asyncio.run(worktree_inventory.read(
        "demo",
        ["list", "--json", "--passive"],
        timeout=5.0,
        prefix=["aw-stub"],
        environment={"TEST": "1"},
    ))
    assert stdout == '{"ok": true, "worktrees": []}'
    assert stderr == ""


def test_worktree_inventory_read_caches_unavailable_owner_within_crawl_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import session_lifecycle_cli

    monkeypatch.setattr(
        session_lifecycle_cli,
        "_agent_worktrees_launch_prefix",
        lambda **_: pytest.fail("unavailable crawl selection should not re-probe"),
    )
    token = worktree_inventory._CRAWL_SELECTION.set(((), None))
    try:
        stdout, stderr = asyncio.run(
            worktree_inventory.read("demo", ["list", "--json", "--passive"], timeout=5.0)
        )
    finally:
        worktree_inventory._CRAWL_SELECTION.reset(token)
    assert stdout is None
    assert stderr == "worktree_owner_unavailable"

