"""Cursor-neutral represented reads must not discover a cursor owner."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2] / "plugins/agent-bridge/src/agent_bridge"


def load(monkeypatch: pytest.MonkeyPatch, name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class Client:
    def __init__(self, represented: bool) -> None:
        self.represented = represented
        self.ensure: list[bool] = []
        self.callers: list[str] = []
        self.bounds: tuple[int | None, int | None] | None = None

    def daemon_supports(self, _version: int, **_kwargs: object) -> bool:
        return self.represented

    def resolve_live_result_target(self, target: str) -> dict[str, str]:
        assert self.represented and target == "native-1"
        return {"session_id": target}

    def get_live_result_snapshot(
        self, target: str, *, max_items: int | None, max_text_chars: int | None,
    ) -> dict[str, Any]:
        assert target == "native-1"
        self.bounds = (max_items, max_text_chars)
        return {"identity": {"snapshot_session_id": target}}

    def get_live_message_receipt(self, target: str, message_id: int) -> dict[str, Any]:
        assert target == "native-1" and message_id == 7
        return {"session_id": target, "message_id": message_id, "stage": "consumed"}

    def get_cursor(self, target: str, *, caller_id: str) -> int:
        assert target == "managed-1"
        self.callers.append(caller_id)
        return 5

    def read_range(self, target: str, *, start: int) -> list[dict[str, Any]]:
        assert target == "managed-1" and start == 6
        return []


def reader(monkeypatch: pytest.MonkeyPatch, represented: bool) -> tuple[ModuleType, Client]:
    package_name = "_bridge_read_caller_control"
    package = ModuleType(package_name)
    package.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, package_name, package)
    load(monkeypatch, package_name + ".bridge_observation_cli", "bridge_observation_cli.py")
    load(monkeypatch, package_name + ".protocol", "protocol.py")
    errors = ModuleType(package_name + ".client")
    monkeypatch.setattr(errors, "BridgeClientError", ValueError, raising=False)
    monkeypatch.setattr(errors, "BridgeConnectionError", ConnectionError, raising=False)
    monkeypatch.setitem(sys.modules, errors.__name__, errors)
    module = load(monkeypatch, package_name + ".session_streaming_cli", "session_streaming_cli.py")
    core = ModuleType(package_name + ".__main__")
    client = Client(represented)

    def get_client(*, ensure: bool = True) -> Client:
        client.ensure.append(ensure)
        return client

    def caller_id(args: argparse.Namespace) -> str:
        if represented:
            pytest.fail("cursor-neutral read attempted Worktrees caller discovery")
        return args.caller or "worktree-cursor"

    def resolve(_client: object, target: str) -> tuple[str, None]:
        return target, None

    def emit(value: object) -> None:
        print(json.dumps(value))

    def renderer(_args: argparse.Namespace) -> None:
        return None

    monkeypatch.setattr(core, "_get_client", get_client, raising=False)
    monkeypatch.setattr(core, "_caller_id_for", caller_id, raising=False)
    monkeypatch.setattr(core, "_resolve_read_target", resolve, raising=False)
    monkeypatch.setattr(core, "_make_renderer", renderer, raising=False)
    monkeypatch.setattr(core, "_json_out", emit, raising=False)
    monkeypatch.setattr(module, "_core", lambda: core)
    return module, client


@pytest.mark.parametrize("message_id,tail", [(7, None), (None, 2)])
def test_represented_read_never_discovers_cursor_owner(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    message_id: int | None, tail: int | None,
) -> None:
    module, client = reader(monkeypatch, represented=True)
    module._cmd_read(argparse.Namespace(
        session_id="native-1", bridge=None, caller=None, json=True,
        message_id=message_id, tail=tail, max_text_chars=256,
    ))
    payload = json.loads(capsys.readouterr().out)
    assert payload["identity"]["snapshot_session_id"] == "native-1"
    assert client.bounds == (tail, 256)
    assert client.ensure == [False]
    if message_id is not None:
        assert payload["message_receipt"]["stage"] == "consumed"
    else:
        assert "message_receipt" not in payload


@pytest.mark.parametrize("caller", [None, "explicit-reader"])
def test_owned_cursor_read_retains_caller_discovery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caller: str | None,
) -> None:
    module, client = reader(monkeypatch, represented=False)
    module._cmd_read(argparse.Namespace(
        session_id="managed-1", bridge=None, caller=caller, json=True, no_follow=True,
    ))
    assert json.loads(capsys.readouterr().out) == {"session_id": "managed-1", "events": []}
    assert client.callers == [caller or "worktree-cursor"]
    assert client.ensure == [False, True]
