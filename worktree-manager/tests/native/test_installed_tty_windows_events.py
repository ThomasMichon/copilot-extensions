"""Portable controls for the hosted diagnostic's exact native attribution."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "libs" / "agent-procutil" / "src"))

from _installed_tty_windows_events import (  # noqa: E402
    FaultOwner, _validated_events, capture_fault_events,
)

_IMAGE = r"C:\fixture\slot\Scripts\python.exe"


def _event() -> dict[str, Any]:
    return {
        "pid": 1234, "birth": 150, "image": _IMAGE, "event_time": 190,
        "id": 1000, "provider": "Application Error", "module": "sample.dll",
        "module_version": "1.2", "exception": "c0000005", "offset": "1234",
    }


@pytest.mark.parametrize(("field", "value"), [
    ("birth", 151), ("image", r"C:\foreign\python.exe"), ("provider", "Unrelated"),
    ("id", 1001), ("event_time", 201), ("event_time", 149), ("exception", "80000001"),
    ("module", r"C:\raw\sample.dll"), ("offset", "not-an-offset"),
])
def test_fault_rows_refuse_unbound_identity_before_projection(field: str, value: object) -> None:
    row = _event()
    row[field] = value
    with pytest.raises(ValueError):
        _validated_events([row], {1234: {"birth": 150, "image": _IMAGE}}, 100, 200)


@pytest.mark.parametrize("invalid", [False, True])
def test_query_captures_only_a_bounded_validated_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: bool,
) -> None:
    from agent_procutil import owned_process

    owners: dict[int, FaultOwner] = {1234: {"birth": 150, "image": _IMAGE}}
    row = _event()
    if invalid:
        row["unexpected"] = "raw event input"
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: "pwsh")

    def capture(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[:5] == ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
        assert "ProviderName = 'Application Error'" in argv[5]
        assert options["binary"] is True and 0 < options["timeout"] <= 1
        assert options["max_stdout_bytes"] == 8192 and options["max_stderr_bytes"] == 1024
        return subprocess.CompletedProcess(argv, 0, json.dumps([row]).encode(), b"unrelated stderr")

    monkeypatch.setattr(owned_process, "run_caller_owned", capture)
    result = capture_fault_events(
        owners, earliest=100, latest=200, deadline=time.monotonic() + 1, env={}, project=tmp_path,
    )
    assert not list(tmp_path.iterdir())
    if invalid:
        assert result == {"status": "unavailable", "events": []}
    else:
        assert result == {"status": "matched", "events": [
            {"pid": 1234, "birth": 150, "module": "sample.dll", "module_version": "1.2",
             "exception": "c0000005", "offset": "1234"},
        ]}


def test_native_query_unconfirmed_cleanup_remains_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil import owned_process
    from plugin_test_containment import UnreapedProcessError

    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: "pwsh")
    failure = owned_process.OwnedCleanupError(None)

    def capture(*_args: object, **_options: object) -> Any:
        raise failure

    monkeypatch.setattr(owned_process, "run_caller_owned", capture)
    with pytest.raises(UnreapedProcessError) as error:
        capture_fault_events(
            {1234: {"birth": 150, "image": _IMAGE}}, earliest=100, latest=200,
            deadline=time.monotonic() + 1, env={}, project=tmp_path,
        )
    assert error.value.__cause__ is failure
