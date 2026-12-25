"""Explicit trace scopes share private storage; readers never run a launch."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from test_command_evidence import _recent, _run
from test_command_evidence import payload as command_payload

payload = command_payload
ROOT = Path(__file__).resolve().parents[3]


def _produce(
    payload: tuple[Path, dict[str, str]], tmp_path: Path, source: str, *,
    standalone_sdk: bool = False,
) -> None:
    script = tmp_path / "trace-producer.py"
    script.write_text(
        "import sys\n"
        "from _command_evidence.process_telemetry.command_errors import "
        "CommandErrorRecorder,current_recorder,recent_traces\n"
        "recorder=current_recorder()\n"
        + source,
        encoding="utf-8",
    )
    if standalone_sdk:
        # Manager runs the formatter as its own -m owner, not inside the
        # automatic archive entry. Use the archive only as an SDK dependency.
        launch = (
            "import runpy,sys;"
            f"sys.path.insert(0,{str(payload[0])!r});"
            "from _command_evidence.process_telemetry.command_errors import CommandErrorRecorder;"
            "recorder=CommandErrorRecorder('fixture-command','fixture-source');"
            f"\nwith recorder.activate(): runpy.run_path({str(script)!r},run_name='__main__')"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", launch], env=payload[1],
            input=b"", capture_output=True, timeout=15, check=False,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
    else:
        result = _run(payload, "run-script", "fixture-command", "fixture-source", str(script), "--")
    assert result.returncode == 0, result.stderr
    assert result.stdout == b""


def _traces(payload: tuple[Path, dict[str, str]], *selectors: str) -> dict[str, Any]:
    result = _run(payload, "traces", *selectors)
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    return cast(dict[str, Any], json.loads(result.stdout))


def test_fresh_trace_reader_keeps_missing_storage_missing(payload: tuple[Path, dict[str, str]]) -> None:
    evidence = _traces(payload)
    assert evidence["trace_schema"] == "command-trace.v1"
    assert evidence["records"] == [] and evidence["exists"] is False
    assert evidence["missing_completion"] == "unknown"
    assert not (Path(payload[1]["HOME"]) / ".copilot-extensions").exists()


def test_trace_survives_temporary_log_removal_and_later_attempts_with_fresh_filtered_reader(
    payload: tuple[Path, dict[str, str]], tmp_path: Path,
) -> None:
    _produce(payload, tmp_path, (
        "from pathlib import Path\n"
        "links={'attempt_id':'a'*32,'launch_id':'b'*12}\n"
        "temporary=Path(__file__).with_suffix('.log')\n"
        "temporary.write_text('private-temporary-canary')\n"
        "assert recorder.record_trace('start','launch-started','Launch started',phase='entry',links=links)\n"
        "assert recorder.record_trace('stage','setup-ready','Safe setup detail',phase='application',links=links)\n"
        "assert recorder.record_trace('finish','wrapper-returned','Wrapper returned',"
        "phase='completion',exit_code=0,elapsed_ms=12.5,links=links)\n"
        "temporary.unlink()\n"
        "for index in range(12):\n"
        "    later=CommandErrorRecorder('fixture-command','fixture-source')\n"
        "    assert later.record_trace('start','launch-started','Later launch',phase='entry')\n"
    ))
    evidence = _traces(payload, "--attempt-id", "a" * 32)
    assert evidence["unavailable"] == []
    records = sorted(evidence["records"], key=lambda record: record["sequence"])
    assert [record["event"] for record in records] == ["start", "stage", "finish"]
    first = int(evidence["automatic_traces"]["supported"])
    assert [record["sequence"] for record in records] == [first, first + 1, first + 2]
    assert len({record["correlation_id"] for record in records}) == 1
    assert all(record["launch_id"] == "b" * 12 for record in records)
    assert records[-1]["exit_code"] == 0 and records[-1]["elapsed_ms"] == 12.5
    assert "private-temporary-canary" not in json.dumps(evidence)
    assert _recent(payload)["records"] == []
    assert _traces(payload, "--launch-id", "b" * 12)["records"] == evidence["records"]
    correlated = _traces(payload, "--correlation-id", records[0]["correlation_id"])["records"]
    assert [record for record in correlated if record.get("attempt_id") == "a" * 32] == evidence["records"]
    assert sorted(record["sequence"] for record in correlated) == list(range(3 + 2 * first))
    assert _traces(payload, "--command", "absent-command")["records"] == []


def test_trace_links_parent_error_cause_and_incomplete_scope_without_claiming_success(
    payload: tuple[Path, dict[str, str]], tmp_path: Path,
) -> None:
    _produce(payload, tmp_path, (
        "assert recorder.record_trace('start','launch-started','Launch started',phase='entry')\n"
        "with CommandErrorRecorder('nested-command','fixture-source').activate() as nested:\n"
        "    assert nested.record_trace('start','setup-started','Setup started',phase='application')\n"
        "    assert nested.record('setup-failed','Setup failed: password=private-secret-canary')\n"
        "    assert nested.record_trace('unknown','observation-lost','Setup outcome unavailable',"
        "phase='completion',completeness='incomplete')\n"
    ))
    records = _traces(payload)["records"]
    parent, = [record for record in records if record["code"] == "launch-started"]
    children = [record for record in records if record["command"] == "nested-command"]
    assert len(children) == 2 and all(record["parent_id"] == parent["correlation_id"] for record in children)
    explicit = [parent, *children]
    assert all(record["exit_code"] is None for record in explicit)
    assert not any(record["event"] == "finish" for record in explicit)
    cause, = _recent(payload)["records"]
    assert cause["correlation_id"] == children[0]["correlation_id"]
    assert "Setup failed:" in cause["message"]
    assert "private-secret-canary" not in json.dumps(cause)


def test_failed_trace_append_keeps_sequence_gap_and_primary_command_result(
    payload: tuple[Path, dict[str, str]], tmp_path: Path,
) -> None:
    _produce(payload, tmp_path, (
        "from unittest.mock import patch\n"
        "assert recorder.record_trace('start','launch-started','Launch started',phase='entry')\n"
        "with patch.object(recorder._store,'write_event',side_effect=OSError('private-storage-canary')):\n"
        "    assert not recorder.record_trace('stage','setup-started','Setup started',phase='application')\n"
        "assert recorder.record_trace('unknown','observation-lost','Evidence incomplete',"
        "phase='completion',completeness='incomplete')\n"
    ))
    evidence = _traces(payload)
    records = sorted(
        (record for record in evidence["records"] if record["code"] in {"launch-started", "observation-lost"}),
        key=lambda record: record["sequence"],
    )
    first = int(evidence["automatic_traces"]["supported"])
    assert [record["sequence"] for record in records] == [first, first + 2]
    assert records[-1]["event"] == "unknown"
    assert "private-storage-canary" not in json.dumps(records)


def test_trace_rejects_unshaped_fields_before_persistence(
    payload: tuple[Path, dict[str, str]], tmp_path: Path,
) -> None:
    _produce(payload, tmp_path, (
        "from unittest.mock import patch\n"
        "invalid=[{'links':{'prompt':'private-prompt-canary'}},"
        "{'elapsed_ms':float('nan')},{'elapsed_ms':-1},{'exit_code':0},"
        "{'links':{'attempt_id':'private argument canary'}}]\n"
        "with patch.object(recorder,'_persist') as persist:\n"
        "    for options in invalid:\n"
        "        assert not recorder.record_trace('stage','setup-started','Setup started',phase='application',**options)\n"
        "    persist.assert_not_called()\n"
    ))
    evidence = _traces(payload)
    assert evidence["exists"] is evidence["automatic_traces"]["supported"]
    assert all(record["code"] in {"application-start", "application-returned"} for record in evidence["records"])


@pytest.mark.parametrize("outcome", ["done", "failed", "incomplete"])
def test_shell_setup_producer_is_discoverable_after_its_temporary_output_is_gone(
    payload: tuple[Path, dict[str, str]], tmp_path: Path, outcome: str,
) -> None:
    _produce(payload, tmp_path, (
        "import os\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0,{str(ROOT / 'libs' / 'update-telemetry' / 'src')!r})\n"
        "from update_telemetry.shell import main\n"
        "import _command_evidence.process_telemetry.command_errors as provider\n"
        "sys.modules['process_telemetry.command_errors']=provider\n"
        "os.environ['WORKTREE_LAUNCH_ID']='launch-fixture'\n"
        "events=Path(__file__).with_suffix('.events')\n"
        "ready=Path(__file__).with_suffix('.ready')\n"
        "log=Path(__file__).with_suffix('.log')\n"
        "records=[('begin','private-number-canary','maintenance'),"
        "('log','INFO','private-output-canary')]\n"
        + (
            f"records += [('end',{outcome!r},'private-result-canary'),('finish','','')]\n"
            if outcome != "incomplete" else
            "records += [('finish','','')]\n"
        )
        + "events.write_bytes(b''.join(field.encode()+b'\\0' for row in records for field in row))\n"
        "sys.argv=['shell','--events',str(events),'--ready',str(ready),'--log',str(log),"
        "'--parent',str(os.getppid()),'--interactive','0']\n"
        f"assert main()=={1 if outcome == 'incomplete' else 0}\n"
        "for path in (events,ready,log): path.unlink(missing_ok=True)\n"
    ), standalone_sdk=True)
    evidence = _traces(payload, "--launch-id", "launch-fixture")
    assert evidence["unavailable"] == []
    records = sorted(evidence["records"], key=lambda record: record["sequence"])
    assert records[0]["code"] == "setup-started"
    assert records[1]["code"] == "maintenance-started"
    assert "private-" not in json.dumps(records)
    assert all(record["command"] == "worktree-launch" for record in records)
    assert all(record["source"] == "shell-setup" for record in records)
    if outcome == "incomplete":
        assert [record["event"] for record in records] == ["start", "stage", "unknown"]
        assert records[-1]["code"] == "setup-incomplete"
        assert records[-1]["completeness"] == "incomplete"
    else:
        assert [record["event"] for record in records] == ["start", "stage", "stage", "finish"]
        assert records[2]["code"] == "maintenance-" + outcome
        assert records[2]["elapsed_ms"] >= 0
    assert all(record["exit_code"] is None for record in records)


def test_shell_setup_does_not_wait_or_write_stderr_when_evidence_is_contended(
    payload: tuple[Path, dict[str, str]], tmp_path: Path,
) -> None:
    _produce(payload, tmp_path, (
        "import contextlib,io,os\n"
        "from pathlib import Path\n"
        "from unittest.mock import patch\n"
        "import _command_evidence.process_telemetry.command_errors as provider\n"
        "from _command_evidence.single_instance_lease.operation import OperationLock\n"
        f"sys.path.insert(0,{str(ROOT / 'libs' / 'update-telemetry' / 'src')!r})\n"
        "from update_telemetry.shell import main\n"
        "sys.modules['process_telemetry.command_errors']=provider\n"
        "os.environ['WORKTREE_LAUNCH_ID']='launch-fixture'\n"
        "assert recorder.record('seed-error','Synthetic storage setup')\n"
        "events=Path(__file__).with_suffix('.events')\n"
        "ready=Path(__file__).with_suffix('.ready')\n"
        "log=Path(__file__).with_suffix('.log')\n"
        "events.write_bytes(b'begin\\0' b'1\\0maintenance\\0end\\0done\\0exit 0\\0finish\\0\\0\\0')\n"
        "sys.argv=['shell','--events',str(events),'--ready',str(ready),'--log',str(log),"
        "'--parent',str(os.getppid()),'--interactive','0']\n"
        "lock=OperationLock(recorder.directory/'.command-errors.lock')\n"
        "lock.acquire()\n"
        "diagnostics=io.StringIO()\n"
        "try:\n"
        "    with patch.object(provider.time,'sleep',side_effect=AssertionError('writer waited')) as sleeper,"
        "contextlib.redirect_stderr(diagnostics):\n"
        "        assert main()==0\n"
        "finally: lock.release()\n"
        "sleeper.assert_not_called()\n"
        "assert diagnostics.getvalue()==''\n"
        "assert ready.read_text()=='finished\\n'\n"
        "assert 'diagnostics degraded' in log.read_text()\n"
        "assert 'Launch setup trace incomplete' in log.read_text()\n"
    ), standalone_sdk=True)
    assert _traces(payload, "--launch-id", "launch-fixture")["records"] == []
