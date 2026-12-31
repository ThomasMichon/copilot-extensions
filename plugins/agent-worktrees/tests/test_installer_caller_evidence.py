"""Fixture-owned installers exercise private caller evidence and relay outcomes."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import update_telemetry as ut

import agent_procutil as procutil
from agent_procutil._output_relay import OutputRelayExitError
from agent_procutil.streaming import SyncProcessOutput
from agent_worktrees import installer_diagnostics, installer_run, update_events
from agent_worktrees import update_runtime as runtime
from agent_worktrees import update_runtime_plan


pytestmark = pytest.mark.real_installer_processes


@pytest.fixture
def private_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    path = Path(__file__).resolve().parents[1] / "scripts" / "installer_diagnostics.py"
    spec = importlib.util.spec_from_file_location("fixture_installer_diagnostics", path)
    assert spec is not None and spec.loader is not None
    helper: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    monkeypatch.setattr(installer_diagnostics, "_helper", lambda: helper)
    environment = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    for key in ("ATTEMPT", "DIRECTORY", "WRITER"):
        environment.pop(f"COPILOT_EXTENSIONS_DIAGNOSTICS_{key}", None)
    return environment


def test_module_failure_records_redacted_caller_evidence(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices: list[str] = []
    monkeypatch.setattr(installer_diagnostics, "_notify", notices.append)
    program = (
        "import os, sys\n"
        "assert 'COPILOT_EXTENSIONS_DIAGNOSTICS_ATTEMPT' not in os.environ\n"
        "print('Source wheel phase: phase=retention state=starting', flush=True)\n"
        "sys.stderr.write('Authorization:\\n' + 'bea' + 'rer synthetic-credential\\n')\n"
        "sys.stderr.write('retention fixture failed\\n' + 'x'*5000 + '\\n')\n"
        "sys.exit(7)\n"
    )
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c", program],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-bridge", output_fd=stream.fileno(),
        )
    assert result.status == "installer exited 7"
    assert result.diagnostics is not None
    directory = Path(result.diagnostics["directory"])
    record = json.loads((directory / "launch-result.json").read_text(encoding="utf-8"))
    assert record["plugin"] == "agent-bridge"
    assert record["native_exit"] == 7
    assert record["relay_exit"] is None
    assert record["publication"] == "unverified"
    assert record["installer_entry"] == "missing"
    assert not any("unavailable" in notice for notice in notices)
    assert record["caller_output"]["phases"]["stdout"] == {
        "phase": "retention", "state": "starting",
    }
    stderr = (directory / "caller-stderr.log").read_text(encoding="utf-8")
    assert "retention fixture failed" in stderr
    assert "synthetic-credential" not in stderr
    assert "xxxx" not in stderr


@pytest.mark.parametrize("exit_code", [0, 1])
def test_module_failure_retains_complete_terminal_stderr_after_noisy_prefix(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    clipped_header = "ization:\nsynthetic-tail-credential\n"
    terminal = "Successor ready; startup completion failed\nincomplete record"
    padding = "x" * (4096 - len(clipped_header) - len(terminal) - 1)
    stderr_tail = f"Author{clipped_header}{padding}\n{terminal}"
    program = (
        "import sys\n"
        "print('Source wheel phase: phase=retention state=starting', flush=True)\n"
        "sys.stderr.write('retention started\\n' + 'install progress\\n'*500)\n"
        f"sys.stderr.write({stderr_tail!r})\n"
        f"sys.exit({exit_code})\n"
    )
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c", program],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert result.rc == exit_code
    assert result.diagnostics is not None
    directory = Path(result.diagnostics["directory"])
    caller = result.diagnostics["caller_output"]
    assert caller["phases"]["stdout"] == {"phase": "retention", "state": "starting"}
    assert "Successor ready" not in (directory / "caller-stderr.log").read_text(encoding="utf-8")
    if exit_code:
        stderr = (directory / caller["stderr_tail_log"]).read_text(encoding="utf-8")
        assert "Successor ready; startup completion failed" in stderr
        assert "synthetic-tail-credential" not in stderr
        assert "incomplete record" not in stderr
    else:
        assert "stderr_tail_log" not in caller
        assert not (directory / "caller-stderr-tail.log").exists()


@pytest.mark.parametrize("line", [b".\n", "é\n".encode("utf-8")])
def test_module_failure_trims_redacted_stderr_tail_from_the_start(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    line: bytes,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({line!r} * 3000 + b'failed\\n'); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert result.rc == 1
    assert result.diagnostics is not None
    caller = result.diagnostics["caller_output"]
    directory = Path(result.diagnostics["directory"])
    tail = (directory / caller["stderr_tail_log"]).read_bytes()
    assert len(tail) <= 4096
    assert tail.endswith(b"failed\n")
    assert set(tail.decode("utf-8").splitlines()) == {line.decode("utf-8").strip(), "failed"}


def test_module_failure_redacts_intact_split_header_at_start_of_tail(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    opaque = b"-".join((b"fixture", b"opaque", b"value"))
    records = b"\n".join((b"Author" + b"ization:", opaque, b"callback failed", b""))
    data = b"p" * (4095 - len(records)) + b"\n" + records
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write(b'progress\\n' * 1000 + {data!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert result.rc == 1
    assert result.diagnostics is not None
    caller = result.diagnostics["caller_output"]
    directory = Path(result.diagnostics["directory"])
    tail = (directory / caller["stderr_tail_log"]).read_bytes()
    assert opaque not in tail
    assert tail.endswith(b"callback failed\n")


@pytest.mark.parametrize("separator", [b"\n", b"\r\n", b" \t\r\n", "\u00a0\n".encode("utf-8")])
def test_module_failure_omits_clipped_credential_after_blank_tail_records(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    separator: bytes,
) -> None:
    opaque = b"-".join((b"fixture", b"opaque", b"value"))
    ending = b"callback failed\n"
    boundary = separator * 4
    padding = b"p" * (4096 - len(boundary + opaque + ending) - 2)
    data = b"Author" + b"ization:\n" + boundary + opaque + b"\n" + padding + b"\n" + ending
    tail = _failed_stderr_tail(tmp_path, private_environment, monkeypatch, data)
    assert opaque not in tail
    assert tail.endswith(ending)


@pytest.mark.parametrize(
    "blank_records",
    [b"\t\r\n", b"\t\r\nAuthor" + b"ization:\r\n\t\r\n", "\u2003\r\n".encode("utf-8"), b"\xa0\r\n"],
)
def test_module_failure_omits_value_after_partial_header_at_tail_boundary(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    blank_records: bytes,
) -> None:
    opaque = b"-".join((b"fixture", b"opaque", b"value"))
    ending = b"callback failed\n"
    records = b"orization:\r\n" + blank_records + opaque + b"\r\n"
    padding = b"p" * (4095 - len(records + ending))
    tail = _failed_stderr_tail(
        tmp_path, private_environment, monkeypatch, b"Auth" + records + padding + b"\n" + ending,
    )
    assert opaque not in tail
    assert tail.endswith(ending)


@pytest.mark.parametrize("separator", [b"", " \t\r\n\u00a0\n".encode("utf-8")])
def test_module_failure_omits_interior_split_header_chain(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    separator: bytes,
) -> None:
    opaque = b"-".join((b"fixture", b"opaque", b"value"))
    header = b"Author" + b"ization:\n"
    ending = b"callback failed\n"
    prelude = b"preparing callback\n"
    records = prelude + header + separator + header + separator + opaque + b"\n" + ending
    data = b"p" * 5000 + b"\n" + records
    tail = _failed_stderr_tail(tmp_path, private_environment, monkeypatch, data)
    assert opaque not in tail
    assert tail.startswith(prelude)
    assert tail.endswith(ending)


def test_module_failure_omits_credential_after_mid_codepoint_clip(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    opaque = b"-".join((b"fixture", b"opaque", b"value"))
    separator = "\u00a0\n".encode("utf-8")
    ending = b"callback failed\n"
    records = separator + opaque + b"\n"
    padding = b"p" * (4096 - len(records + ending))
    data = b"Author" + b"ization:\n" + records + padding + b"\n" + ending
    assert data[-4096:].startswith(separator[1:])
    tail = _failed_stderr_tail(tmp_path, private_environment, monkeypatch, data)
    assert opaque not in tail
    assert tail.endswith(ending)


def test_module_failure_keeps_terminal_record_after_clipped_long_line(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _failed_stderr_tail(
        tmp_path, private_environment, monkeypatch, b"x" * 5000 + b"\nfailed\n",
    ) == b"failed\n"


def _failed_stderr_tail(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    data: bytes,
) -> bytes:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({data!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert result.rc == 1
    assert result.diagnostics is not None
    directory = Path(result.diagnostics["directory"])
    filename = result.diagnostics["caller_output"]["stderr_tail_log"]
    assert isinstance(filename, str)
    return (directory / filename).read_bytes()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native Job and relay plumbing")
@pytest.mark.parametrize("require_tree_exit", [False, True])
def test_receiptless_relay_exit_does_not_invent_an_installer_exit(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    require_tree_exit: bool,
) -> None:
    spawn = procutil.spawn_sync_in_kill_on_close_job

    def spawn_failing_relay(
        _argv: list[str], **kwargs: Any,
    ) -> tuple[subprocess.Popen[bytes], Any]:
        return spawn(
            [sys.executable, "-I", "-B", "-c",
             "import sys; sys.stdin.buffer.read(1); sys.exit(1)"],
            **kwargs,
        )

    monkeypatch.setattr(procutil, "spawn_sync_in_kill_on_close_job", spawn_failing_relay)
    with (tmp_path / "output").open("wb") as stream:
        run = partial(
            installer_run.run_installer,
            [sys.executable, "-I", "-B", "-c",
             "import time; print('staged', flush=True); time.sleep(20)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-index", output_fd=stream.fileno(),
            receipt=lambda: pytest.fail("relay failure must not judge publication"),
            require_tree_exit=require_tree_exit,
        )
        if require_tree_exit:
            with pytest.raises(installer_run.InstallerCleanupError, match="installer exit unknown"):
                run()
            root = tmp_path / ".copilot-extensions" / "installer-diagnostics"
            [record_path] = root.glob("*/launch-result.json")
        else:
            result = run()
            assert "installer exit unknown" in result.status
            assert result.rc is None and not result.receipt_complete
            assert result.diagnostics is not None
            record_path = Path(result.diagnostics["directory"]) / "launch-result.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["plugin"] == "agent-index"
    assert record["outcome"] == "interrupted"
    assert record["native_exit"] is None
    assert record["relay_exit"] == 1
    assert record["publication"] == "unverified"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job timeout retirement")
def test_relay_exit_during_timeout_cleanup_keeps_native_exit_unknown(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait = SyncProcessOutput.wait
    kill_tree = installer_run._kill_tree
    timed_out = False
    retired = False

    def timeout_once(capture: SyncProcessOutput, *args: Any, **kwargs: Any) -> None:
        nonlocal timed_out
        if not timed_out:
            timed_out = True
            raise subprocess.TimeoutExpired("fixture installer", 1)
        wait(capture, *args, **kwargs)

    def fail_after_retirement(
        proc: subprocess.Popen[Any], job: procutil.JobHandle | None,
        capture: SyncProcessOutput | None = None,
    ) -> str:
        nonlocal retired
        output = kill_tree(proc, job, capture)
        if not retired:
            retired = True
            assert proc.poll() is not None
            raise OutputRelayExitError(1)
        return output

    monkeypatch.setattr(SyncProcessOutput, "wait", timeout_once)
    monkeypatch.setattr(installer_run, "_kill_tree", fail_after_retirement)
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             "import time; time.sleep(120)"],
            cwd=tmp_path, env=private_environment, deadline_s=1,
            diagnostics=True, diagnostic_plugin="agent-index", output_fd=stream.fileno(),
            receipt=lambda: pytest.fail("timeout cleanup must not judge publication"),
        )
    assert retired and result.rc is None and not result.receipt_complete
    assert result.diagnostics is not None
    assert result.diagnostics["native_exit"] is None
    assert result.diagnostics["relay_exit"] == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job final settlement")
def test_strict_final_settlement_records_already_observed_native_exit(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    settle = installer_run._settle_strict_tree

    def fail_final_settlement(
        proc: subprocess.Popen[Any], job: procutil.JobHandle | None,
        capture: SyncProcessOutput | None,
    ) -> None:
        assert proc.returncode == 9
        settle(proc, job, capture)
        raise OutputRelayExitError(1)

    monkeypatch.setattr(installer_run, "_settle_strict_tree", fail_final_settlement)
    with (tmp_path / "output").open("wb") as stream:
        with pytest.raises(installer_run.InstallerCleanupError, match="installer exit 9"):
            installer_run.run_installer(
                [sys.executable, "-I", "-B", "-c", "raise SystemExit(9)"],
                cwd=tmp_path, env=private_environment, deadline_s=10,
                diagnostics=True, diagnostic_plugin="agent-index", output_fd=stream.fileno(),
                require_tree_exit=True,
                receipt=lambda: pytest.fail("unverified settlement must not judge publication"),
            )
    root = tmp_path / ".copilot-extensions" / "installer-diagnostics"
    [record_path] = root.glob("*/launch-result.json")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["native_exit"] == 9
    assert record["relay_exit"] == 1
    assert record["publication"] == "unverified"


@pytest.mark.parametrize("marker_order", ["wheel-first", "installer-first"])
@pytest.mark.parametrize("receipt_matched", [False, True])
def test_reconcile_native_exit_without_receipt_preserves_terminal_phase_and_safe_diagnostic(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    marker_order: str, receipt_matched: bool,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    events_path = tmp_path / "events.jsonl"
    run_log = ut.Run(run_id="test-run", events_path=events_path, proc="engine", owner="owner", is_owner=True, enabled=True)
    monkeypatch.setattr(update_events, "_run", run_log)

    markers = (
        "Source wheel phase: phase=offline state=failed\n"
        "Source wheel phase: phase=acquisition state=starting\n"
        "Installer phase: start\n"
        if marker_order == "wheel-first"
        else "Installer phase: start\n"
        "Source wheel phase: phase=offline state=failed\n"
        "Source wheel phase: phase=acquisition state=starting\n"
    )
    program = (
        "import sys\n"
        "sys.stderr.write('Source wheel phase: phase=retention state=starting\\n')\n"
        "sys.stderr.write('Installer phase: prepare\\n')\n"
        "sys.stderr.write('install progress\\n' * 400)\n"
        f"sys.stderr.write({markers!r})\n"
        "sys.stderr.write('Authorization:\\n' + 'bea' + 'rer synthetic-secret\\n')\n"
        "sys.stderr.write('RuntimeError: startup probe failed ([WinError 5] Access is denied)\\n')\n"
        "sys.stderr.write('installer_wheel_inputs.WheelError: backend reported invalid build requirements\\n')\n"
        "sys.stderr.write('Native Worktrees installer failed (exit 1)\\n')\n"
        "sys.stderr.write('Request failed: access_token=\"synthetic-access-token\"\\n')\n"
        "sys.stderr.write('Request failed: access_token: opaquevalue123\\n')\n"
        "sys.stderr.write('Request failed: client_secret: opaquevalue456\\n')\n"
        "sys.stderr.write('Request failed: api_key: opaquevalue789\\n')\n"
        "sys.stderr.write('RuntimeError: accessToken: camelval1\\n')\n"
        "sys.stderr.write('RuntimeError: clientSecret: camelval2\\n')\n"
        "sys.stderr.write('RuntimeError: apiKey: camelval3\\n')\n"
        "sys.stderr.write('client_secret:\\n\\nRuntimeError: leaked-after-blank\\n')\n"
        "sys.stderr.write('api_key:\\nSet-Cookie:\\nRuntimeError: leaked-after-chain\\n')\n"
        "sys.stderr.write('HTTP error: Set-Cookie: session=synthetic-session; HttpOnly\\n')\n"
        "sys.stderr.write('Download failed https://example.com/a?token=synthetic,private-secret#frag\\n')\n"
        "sys.stderr.write('Download bslash https://example.com/artifact,path=C:\\\\Users\\\\Example\\\\private\\\\slot\\n')\n"
        "sys.stderr.write('Authorization:\\nAuthorization:\\nmultiline-secret\\n')\n"
        "sys.stderr.write('Bea' + 'rer \\x1b[31mansi-secret\\x1b[0m\\n')\n"
        "sys.stderr.write('Bea' + 'rer \\x01ctrl-secret\\n')\n"
        "sys.stderr.write('Bea' + 'rer \"quoted-bearer-secret\"\\n')\n"
        "sys.stderr.write('RuntimeError: {\"url\":\"https://example.com/a\",\"path\":\"/operator-private/slot\"}\\n')\n"
        "sys.stderr.write('Path1: /operator-private\\n')\n"
        "sys.stderr.write('Path2: /\\u00e1l\\u00eece/private/f\\n')\n"
        "sys.stderr.write('Path3: C:/Work/private/f\\n')\n"
        "sys.stderr.write('Path4: //server-private/share-private/slot\\n')\n"
        "sys.stderr.write(\"Relative slash 'private-project/config.json'\\n\")\n"
        "sys.stderr.write(\"Relative backslash 'private-project\\\\config.json'\\n\")\n"
        "sys.stderr.write(\"Ambiguous apostrophe '/home/example/O' Private Project'\\n\")\n"
        "sys.stderr.write('Ambiguous path C:\\\\Users\\\\Alice\\\\My Secret File\\n')\n"
        "sys.stderr.write('Traceback (most recent call last):\\n')\n"
        "sys.stderr.write('  File \"C:\\\\Users\\\\example\\\\install_source.py\", line 864, in main\\n')\n"
        "sys.stderr.write('    engine._child(cmd)\\n')\n"
        "sys.stderr.write(\"subprocess.CalledProcessError: Command ['C:\\\\\\\\Users\\\\\\\\example\\\\\\\\python.exe'] returned non-zero exit status 1.\\n\")\n"
        "sys.exit(1)\n"
    )
    step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-dispatch",
        phase="runtime_reconcile",
        payload=tmp_path,
        runtime_root=tmp_path / "runtime",
        environment=private_environment,
        target_version="1.0.0",
        argv=(sys.executable, "-I", "-B", "-c", program),
        deadline_s=15,
    )
    monkeypatch.setattr(
        "agent_worktrees.reconcile.runtime_deployed_version",
        lambda _name, *, root: "1.0.0" if receipt_matched else None,
    )
    status = runtime._execute_runtime_step(step)
    assert status == "installer exited 1"

    root = tmp_path / ".copilot-extensions" / "installer-diagnostics"
    [record_path] = root.glob("*/launch-result.json")
    helper = installer_diagnostics._helper()
    record = helper._read_record(record_path)
    assert record["plugin"] == "agent-dispatch"
    assert record["outcome"] == "returned"
    assert record["native_exit"] == 1
    assert record["relay_exit"] is None
    assert record["publication"] == ("receipt-matched" if receipt_matched else "unverified")
    assert record["installer_entry"] == "missing"
    assert record["missing_diagnostics"] is True

    caller = record["caller_output"]
    assert caller["status"] == "available"
    assert caller["phases"]["stderr"] == {"phase": "retention", "state": "starting"}
    assert caller["phases"]["stderr_tail"] == {"phase": "offline", "state": "failed"}
    assert caller["phases"]["installer"] == {"phase": "prepare", "state": "entered"}
    assert caller["phases"]["installer_tail"] == {"phase": "start", "state": "entered"}
    diagnostic = caller["diagnostic"]
    expected_msg = (
        "RuntimeError: startup probe failed ([WinError 5] Access is denied)\n"
        "installer_wheel_inputs.WheelError: backend reported invalid build requirements\n"
        "Native Worktrees installer failed (exit 1)"
    )
    assert expected_msg in diagnostic
    for forbidden in (
        "synthetic-secret", "synthetic-access-token", "opaquevalue123", "opaquevalue456",
        "opaquevalue789", "camelval1", "camelval2", "camelval3",
        "leaked-after-blank", "leaked-after-chain", "synthetic-session", "Set-Cookie",
        "private-secret", "artifact", "multiline-secret", "ansi-secret", "ctrl-secret",
        "quoted-bearer-secret", "operator-private", "\u00e1l\u00eece", "server-private",
        "config.json", "Private Project", "Secret File", "Users", "Traceback",
        "install_source.py", "engine._child", "invocation diagnostic record omitted",
    ):
        assert forbidden not in diagnostic

    lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    diag_events = [item for item in lines if item.get("event") == "info" and "installer_diagnostics" in item.get("details", {})]
    assert len(diag_events) == 1
    emitted = diag_events[0]["details"]["installer_diagnostics"]
    assert emitted["native_exit"] == 1
    assert emitted["relay_exit"] is None
    assert emitted["publication"] == ("receipt-matched" if receipt_matched else "unverified")
    assert emitted["missing_diagnostics"] is True
    assert emitted["caller_output"]["phases"]["stderr_tail"] == {"phase": "offline", "state": "failed"}
    assert emitted["caller_output"]["phases"]["installer"] == {"phase": "prepare", "state": "entered"}
    assert emitted["caller_output"]["phases"]["installer_tail"] == {"phase": "start", "state": "entered"}
    assert expected_msg in emitted["caller_output"]["diagnostic"]


def test_clipped_tail_boundary_cannot_spoof_terminal_phase(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    boundary = b"Source wheel phase: phase=offline state=failed\n"
    ending = b"RuntimeError: plain terminal failure\n"
    # Position the phase line right across the 4096-byte tail boundary with no later phase line.
    padding = b"p" * (4096 - len(boundary) - len(ending) + 6)
    data = b"prefix\n" + padding + boundary + ending
    with (tmp_path / "output").open("wb") as stream:
        result = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({data!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-logger", output_fd=stream.fileno(),
        )
    assert result.rc == 1
    assert result.diagnostics is not None
    caller = result.diagnostics["caller_output"]
    assert "stderr_tail" not in caller["phases"]
    assert "installer" not in caller["phases"]
    assert caller["diagnostic"] == "RuntimeError: plain terminal failure"
    assert "installer_tail" not in caller["phases"]


@pytest.mark.parametrize("header", [b"client_secret:\n", b"client_secret:\x1b[0m\n", b"31mBea" + b"rer\n", b"api_key:\n", b"access_token:\n", b"ret:\n"])
def test_tail_boundary_credential_header_omits_value_after_blank_and_chain(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    header: bytes,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    ending = b"RuntimeError: safe final failure\n"
    records = header + b"\xff\napi_key:\x1b[0m\n\nRuntimeError: leaked-boundary-value\n" + ending
    padding = b"p" * (4096 - len(records))
    data = b"prefix\n" + padding + records
    with (tmp_path / "out-cred-boundary").open("wb") as stream:
        res = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({data!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert res.rc == 1
    assert res.diagnostics is not None
    diag = res.diagnostics["caller_output"]["diagnostic"]
    assert diag == "RuntimeError: safe final failure"
    assert "leaked-boundary-value" not in diag

    # Prefix path: replacement-only record (\xff) and ANSI reset after credential header.
    prefix_data = (
        b"client_secret:\n\xff\nRuntimeError: confidential-value\n"
        b"client_secret:\x1b[0m\nRuntimeError: ansi-hdr-value\n"
        b"Authorization:\x1b[0m\nRuntimeError: ansi-auth-value\n"
        b"RuntimeError: safe prefix failure\n"
    )
    with (tmp_path / "out-cred-prefix").open("wb") as stream:
        pres = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({prefix_data!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert pres.rc == 1
    assert pres.diagnostics is not None
    pdiag = pres.diagnostics["caller_output"]["diagnostic"]
    assert pdiag == "RuntimeError: safe prefix failure"
    assert "confidential-value" not in pdiag
    assert "ansi-hdr-value" not in pdiag
    assert "ansi-auth-value" not in pdiag
    pstderr = (Path(pres.diagnostics["directory"]) / "caller-stderr.log").read_text(encoding="utf-8")
    assert "ansi-auth-value" not in pstderr


def test_unusable_tail_falls_back_to_usable_prefix_diagnostic(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    tb_block = (
        "Traceback (most recent call last):\n"
        '  File "C:\\Users\\example\\install_source.py", line 1, in <module>\n'
        "    main(arg)\n"
        "    ~~~~^^^^^\n"
        "subprocess.CalledProcessError: Command ['python.exe'] returned non-zero exit status 1.\n"
    )
    payload = "RuntimeError: actual failure\n" + tb_block * 40
    with (tmp_path / "out-fallback").open("wb") as stream:
        res = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.write({payload!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert res.rc == 1
    assert res.diagnostics is not None
    caller = res.diagnostics["caller_output"]
    assert "stderr_tail_log" in caller
    assert caller["diagnostic"] == "RuntimeError: actual failure"


def test_diagnostic_excerpt_respects_event_budget_and_omits_unsafe_only_stderr(
    tmp_path: Path, private_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(installer_diagnostics, "_notify", lambda _message: None)
    events_path = tmp_path / "budget-events.jsonl"
    run_log = ut.Run(run_id="budget-run", events_path=events_path, proc="engine", owner="owner", is_owner=True, enabled=True)
    monkeypatch.setattr(update_events, "_run", run_log)

    # Long allowlisted stderr line: bounded strictly within event and record JSON budgets.
    noisy = b"RuntimeError: " + (b"failure-detail-record " * 150) + b"\n"
    with (tmp_path / "out-noisy").open("wb") as stream:
        noisy_res = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({noisy!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-dispatch", output_fd=stream.fileno(),
        )
    assert noisy_res.diagnostics is not None
    update_events.installer_diagnostics("agent-dispatch@copilot-extensions", noisy_res.diagnostics, phase="runtime_reconcile")
    helper = installer_diagnostics._helper()
    helper._read_record(Path(noisy_res.diagnostics["directory"]) / "launch-result.json")
    emitted_lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert emitted_lines[-1]["details"] != {"truncated": True}
    assert "installer_diagnostics" in emitted_lines[-1]["details"]
    assert "diagnostic" in emitted_lines[-1]["details"]["installer_diagnostics"]["caller_output"]

    # Unsafe/omission-only stderr (including repeated/split headers and masked schemes): no excerpt invented.
    unsafe_only = (
        "Authorization:\nAuthorization:\nsynthetic-secret\n"
        "Authorization:\n" + "bea" + "rer synthetic-secret\n"
        + "bea" + "rer synthetic-secret\n"
        + "bea" + "rer\nsynthetic-secret\n"
        + "ba" + "sic c3ludGhldGlj\n"
        "Traceback (most recent call last):\n"
        '  File "C:\\Users\\example\\install_source.py", line 1, in <module>\n'
        "    main()\n"
        "subprocess.CalledProcessError: Command ['python.exe'] returned non-zero exit status 1.\n"
    )
    with (tmp_path / "out-unsafe").open("wb") as stream:
        unsafe_res = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.write({unsafe_only!r}); sys.exit(1)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-logger", output_fd=stream.fileno(),
        )
    assert unsafe_res.diagnostics is not None
    assert "diagnostic" not in unsafe_res.diagnostics["caller_output"]

    # Exit 0 control: no diagnostic excerpt or stderr_tail_log emitted.
    with (tmp_path / "out-ok").open("wb") as stream:
        ok_res = installer_run.run_installer(
            [sys.executable, "-I", "-B", "-c",
             "import sys; sys.stderr.write('normal stderr\\n'); sys.exit(0)"],
            cwd=tmp_path, env=private_environment, deadline_s=10,
            diagnostics=True, diagnostic_plugin="agent-logger", output_fd=stream.fileno(),
        )
    assert ok_res.rc == 0
    assert ok_res.diagnostics is not None
    assert "diagnostic" not in ok_res.diagnostics["caller_output"]
    assert "stderr_tail_log" not in ok_res.diagnostics["caller_output"]
