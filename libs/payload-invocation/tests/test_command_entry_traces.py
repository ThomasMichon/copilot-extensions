"""Real archive entry scopes and fresh-process discovery on the qualified host."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, cast

import pytest

from test_command_evidence import _run
from test_command_evidence import payload as command_payload

payload = command_payload
pytestmark = pytest.mark.skipif(os.name != "nt", reason="automatic entry writer is Windows-qualified")


def _traces(payload: tuple[Path, dict[str, str]], launch_id: str = "fixture-launch") -> list[dict[str, Any]]:
    result = _run(payload, "traces", "--launch-id", launch_id, "--limit", "50")
    assert result.returncode == 0 and not result.stderr, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["automatic_traces"] == {
        "supported": True, "scope": "reader-platform",
        "coverage": "same-interpreter-application-entry",
    }
    return cast(list[dict[str, Any]], evidence["records"])


@pytest.mark.parametrize("outcome", ["returned", "exit-zero", "exit-error", "exception", "interrupt", "hard-exit"])
def test_real_entry_preserves_primary_streams_results_and_unknown_completion(
    payload: tuple[Path, dict[str, str]], outcome: str,
) -> None:
    payload[1]["WORKTREE_LAUNCH_ID"] = "fixture-launch"
    script = Path(payload[1]["HOME"]) / "private-script-canary.py"
    script.write_text(
        "import os,sys\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read());sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write(b'ordinary stderr\\n');sys.stderr.buffer.flush()\n"
        "kind=sys.argv[1]\n"
        "if kind=='exit-zero': raise SystemExit(0)\n"
        "if kind=='exit-error': raise SystemExit(37)\n"
        "if kind=='exception': raise ValueError('private-exception-canary')\n"
        "if kind=='interrupt': raise KeyboardInterrupt\n"
        "if kind=='hard-exit': os._exit(17)\n",
        encoding="utf-8",
    )
    data = b"private-stdin-canary\x00\xff"
    baseline = subprocess.run(
        [sys.executable, "-I", "-B", str(script), outcome, "private-argument-canary"],
        env=payload[1], input=data, capture_output=True, check=False, timeout=15,
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
    )
    result = _run(
        payload, "run-script", "fixture-command", "fixture-source", str(script), "--",
        outcome, "private-argument-canary", data=data,
    )
    assert result.returncode == baseline.returncode
    assert result.stdout == baseline.stdout == data
    assert result.stderr.startswith(b"ordinary stderr\n"), result.stderr
    if outcome in ("returned", "exit-zero", "exit-error", "hard-exit"):
        assert result.stderr == baseline.stderr
    records = sorted(_traces(payload), key=lambda record: record["sequence"])
    if outcome == "hard-exit":
        assert all(record["event"] == "start" for record in records)
        return
    assert [record["sequence"] for record in records] == [0, 1]
    assert len({record["correlation_id"] for record in records}) == 1
    assert records[0]["event"] == "start"
    terminal = records[-1]
    unknown = outcome in ("exception", "interrupt")
    assert terminal["event"] == ("unknown" if unknown else "finish")
    assert terminal["exit_code"] == (None if unknown else baseline.returncode)
    assert terminal["completeness"] == ("incomplete" if unknown else "metadata-only")
    assert all(record.get("parent_id") != record["correlation_id"] for record in records)
    assert "private-" not in json.dumps(records)
    errors = json.loads(_run(payload, "recent").stdout)["records"]
    assert all(record["correlation_id"] == terminal["correlation_id"] for record in errors)


def test_trace_storage_failure_does_not_turn_success_into_retry(
    payload: tuple[Path, dict[str, str]],
) -> None:
    payload[1]["WORKTREE_LAUNCH_ID"] = "fixture-launch"
    (Path(payload[1]["HOME"]) / ".copilot-extensions").write_text("not a directory")
    result = _run(payload, "run", "fixture-command", "fixture-source", "fixture", "--", "no-op")
    assert result.returncode == 0 and not result.stdout
    assert b"evidence unavailable" in result.stderr or b"evidence incomplete" in result.stderr
    assert _traces(payload) == []


def test_original_entry_is_discoverable_after_twelve_later_commands(
    payload: tuple[Path, dict[str, str]],
) -> None:
    payload[1]["WORKTREE_LAUNCH_ID"] = "fixture-launch"
    command = ("run", "fixture-command", "fixture-source", "fixture", "--", "no-op")
    result = _run(payload, *command)
    assert result.returncode == 0 and not result.stdout and not result.stderr
    original = _traces(payload)
    for index in range(12):
        payload[1]["WORKTREE_LAUNCH_ID"] = f"later-launch-{index}"
        result = _run(payload, *command)
        assert result.returncode == 0 and not result.stdout and not result.stderr
    assert _traces(payload) == original


def test_automatic_entry_and_concurrent_explicit_scopes_have_one_sequence(
    payload: tuple[Path, dict[str, str]],
) -> None:
    payload[1]["WORKTREE_LAUNCH_ID"] = "fixture-launch"
    script = Path(payload[1]["HOME"]) / "concurrent-scopes.py"
    script.write_text(
        "import threading\n"
        "from _command_evidence.process_telemetry.command_errors import current_recorder\n"
        "recorder=current_recorder()\n"
        "def produce(worker):\n"
        "    for index in range(10):\n"
        "        assert recorder.record_trace('stage',f'explicit-stage-{worker}-{index}',"
        "'Explicit producer detail',phase='application',links={'launch_id':'fixture-launch'})\n"
        "workers=[threading.Thread(target=produce,args=(index,)) for index in range(2)]\n"
        "for worker in workers: worker.start()\n"
        "for worker in workers:\n"
        "    worker.join(5)\n"
        "    assert not worker.is_alive()\n",
        encoding="utf-8",
    )
    result = _run(
        payload, "run-script", "fixture-command", "fixture-source", str(script), "--",
    )
    assert result.returncode == 0 and not result.stdout and not result.stderr, result.stderr
    records = sorted(_traces(payload), key=lambda record: record["sequence"])
    assert [record["sequence"] for record in records] == list(range(22))
    assert records[0]["code"] == "application-start"
    assert records[-1]["code"] == "application-returned"
    assert len({record["correlation_id"] for record in records}) == 1
