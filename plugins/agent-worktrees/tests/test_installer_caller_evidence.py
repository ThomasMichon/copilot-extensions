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

import agent_procutil as procutil
from agent_procutil._output_relay import OutputRelayExitError
from agent_procutil.streaming import SyncProcessOutput
from agent_worktrees import installer_diagnostics, installer_run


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
