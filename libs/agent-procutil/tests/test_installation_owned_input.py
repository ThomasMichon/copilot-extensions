"""Unit tests for optional bounded stdin forwarding on run_installation_owned."""
from __future__ import annotations

import subprocess
from typing import Any

import pytest

from agent_procutil import _caller_owned as protocol
from agent_procutil import owned_process as ownership


@pytest.mark.parametrize("contained", [False, True])
def test_installation_owned_forwards_optional_bounded_stdin(
    monkeypatch: pytest.MonkeyPatch, contained: bool,
) -> None:
    """run_installation_owned forwards input_text while respecting contained_test_mode."""
    observed: list[dict[str, Any]] = []
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1" if contained else "0")

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed.append(kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(protocol, "run", fake_run)
    ownership.run_installation_owned(
        ["driver", "start"],
        timeout=5.0,
        max_stdout_bytes=4096,
        max_stderr_bytes=4096,
        input_text='{"name":"m"}',
    )
    assert observed[-1]["input_text"] == '{"name":"m"}'
    assert observed[-1]["allow_daemon_breakaway"] is not contained

    ownership.run_installation_owned(
        ["installer"],
        timeout=5.0,
        max_stdout_bytes=4096,
        max_stderr_bytes=4096,
    )
    assert observed[-1]["input_text"] is None
    assert observed[-1]["allow_daemon_breakaway"] is not contained
