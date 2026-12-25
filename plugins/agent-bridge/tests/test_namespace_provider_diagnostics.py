"""Regression tests for CLI namespace provider failure logging and agents CLI warnings."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import inventory_cli
from agent_bridge.agent_registry_namespace import (
    CliNamespaceResolver,
    NamespaceListIncomplete,
    _stderr_tail,
)


def test_stderr_tail_extracts_bounded_final_lines() -> None:
    tb = (
        "Traceback (most recent call last):\n"
        "  File \"launcher.py\", line 12, in <module>\n"
        "    check_python()\n"
        "RuntimeError: Python 3.10+ is required on PATH\n\n"
    )
    assert _stderr_tail(tb) == (
        'File "launcher.py", line 12, in <module> | '
        "check_python() | "
        "RuntimeError: Python 3.10+ is required on PATH"
    )
    assert _stderr_tail("   \n\t\n") == ""
    long_line = "prefix " + ("x" * 300) + " Python 3.10+ is required on PATH"
    bounded = _stderr_tail(long_line, max_chars=80)
    assert len(bounded) == 80
    assert bounded.startswith("...")
    assert bounded.endswith("Python 3.10+ is required on PATH")


@pytest.mark.asyncio
async def test_resolve_logs_provider_stderr_tail_while_keeping_sanitized_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resolver = CliNamespaceResolver(
        "codespace",
        "agent-codespaces",
        command=[
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('Traceback:\\nRuntimeError: Python 3.10+ is required on PATH\\n'); sys.exit(1)",
        ],
    )

    with (
        caplog.at_level(logging.WARNING, logger="agent-bridge"),
        pytest.raises(RuntimeError) as exc_info,
    ):
        await resolver.resolve("box-1")

    assert str(exc_info.value) == "CLI namespace provider exited with status 1 during resolution"
    assert "Python 3.10+" not in str(exc_info.value)
    assert any(
        "CLI namespace 'codespace:' resolution failed (exit 1):" in rec.message
        and "Python 3.10+ is required on PATH" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_list_logs_provider_stderr_tail_and_raises_incomplete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resolver = CliNamespaceResolver(
        "codespace",
        "agent-codespaces",
        command=[
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('RuntimeError: Python 3.10+ is required on PATH\\n'); sys.exit(1)",
        ],
    )

    with (
        caplog.at_level(logging.WARNING, logger="agent-bridge"),
        pytest.raises(NamespaceListIncomplete) as exc_info,
    ):
        await resolver.list()

    assert str(exc_info.value) == "agent-codespaces namespace-list exited 1"
    assert any(
        "CLI namespace 'codespace:' enumeration failed (exit 1):" in rec.message
        and "Python 3.10+ is required on PATH" in rec.message
        for rec in caplog.records
    )


def test_cmd_agents_warns_on_incomplete_namespaces_in_text_mode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeClient:
        def list_agents_with_incomplete(self, **kwargs: Any) -> tuple[list[dict[str, Any]], list[str], list[str], bool]:
            del kwargs
            return [], [], ["codespace", "container"], True

    fake_core = SimpleNamespace(
        _get_client=lambda: FakeClient(),
        _PROJECT_OVERRIDE=None,
        _PROJECT_ROUTED=False,
        _sender_repo=lambda: None,
        _json_out=lambda data: print(json.dumps(data)),
    )
    monkeypatch.setattr(inventory_cli, "_core", lambda: fake_core)

    inventory_cli._cmd_agents(argparse.Namespace(json=False, all_projects=True, stream=False))
    captured = capsys.readouterr()
    assert "(no agents registered)" in captured.out
    assert "[WARN] namespace provider(s) failed to enumerate: codespace:, container:" in captured.err


def test_cmd_agents_json_keeps_stdout_valid_json_while_warning_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeClient:
        def list_agents_with_incomplete(self, **kwargs: Any) -> tuple[list[dict[str, Any]], list[str], list[str], bool]:
            del kwargs
            return [{"name": "local-a", "display_name": "Local A"}], [], ["codespace"], True

    fake_core = SimpleNamespace(
        _get_client=lambda: FakeClient(),
        _PROJECT_OVERRIDE=None,
        _PROJECT_ROUTED=False,
        _sender_repo=lambda: None,
        _json_out=lambda data: print(json.dumps(data)),
    )
    monkeypatch.setattr(inventory_cli, "_core", lambda: fake_core)

    inventory_cli._cmd_agents(argparse.Namespace(json=True, all_projects=True, stream=False))
    captured = capsys.readouterr()
    assert json.loads(captured.out) == [{"name": "local-a", "display_name": "Local A"}]
    assert "[WARN] namespace provider(s) failed to enumerate: codespace:" in captured.err


def test_cmd_agents_emits_no_warning_when_all_namespaces_succeed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeClient:
        def list_agents_with_incomplete(self, **kwargs: Any) -> tuple[list[dict[str, Any]], list[str], list[str], bool]:
            del kwargs
            return [{"name": "local-a"}], [], [], True

    fake_core = SimpleNamespace(
        _get_client=lambda: FakeClient(),
        _PROJECT_OVERRIDE=None,
        _PROJECT_ROUTED=False,
        _sender_repo=lambda: None,
        _json_out=lambda data: print(json.dumps(data)),
    )
    monkeypatch.setattr(inventory_cli, "_core", lambda: fake_core)

    inventory_cli._cmd_agents(argparse.Namespace(json=True, all_projects=True, stream=False))
    captured = capsys.readouterr()
    assert json.loads(captured.out) == [{"name": "local-a"}]
    assert captured.err == ""
