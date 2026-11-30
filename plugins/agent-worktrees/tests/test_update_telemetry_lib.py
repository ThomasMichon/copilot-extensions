"""Contract tests for the shared update-run telemetry library (``libs/update-telemetry``).

They live in this suite because agent-worktrees consumes the library as a path
dependency; the schemas and golden fixtures stay with the library itself.
"""

from __future__ import annotations

import errno
import itertools
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import update_telemetry as ut
from update_telemetry import run as run_mod

_PLUGIN = Path(__file__).resolve().parents[1]


def _lib_root() -> Path:
    """The library checkout: the editable source, a plugin-local copy, or the repo's."""
    candidates = (
        Path(ut.__file__).resolve().parents[2],
        _PLUGIN / "libs" / "update-telemetry",
        _PLUGIN.parents[1] / "libs" / "update-telemetry",
    )
    for candidate in candidates:
        if (candidate / "schemas").is_dir() and (candidate / "fixtures").is_dir():
            return candidate
    raise AssertionError("libs/update-telemetry (schemas + fixtures) not found")


LIB = _lib_root()
SCHEMAS = LIB / "schemas"
FIXTURES = LIB / "fixtures"
ENV_KEYS = (ut.ENV_RUN_ID, ut.ENV_EVENTS, ut.ENV_OWNER)


@pytest.mark.parametrize("interactive", [False, True])
def test_shell_progress_shares_clocks_sinks_and_continuation_redaction(interactive):
    import io
    from datetime import datetime, timezone

    from update_telemetry.shell import ShellProgress

    log = io.StringIO()
    terminal = io.StringIO()
    wall = [datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)]
    clock = [10.0]
    flow = ShellProgress(
        log, terminal, interactive=interactive,
        wall=lambda: wall[0], monotonic=lambda: clock[0],
    )
    secret = "-".join(("synthetic", "shell", "credential"))
    with flow.root:
        flow.record("status", "INFO", "planning")
        flow.record("begin", "1", "reconcile/pass-1/example")
        clock[0] = 12.0
        wall[0] = wall[0].replace(hour=11)
        flow.record("log", "INFO", "".join(("Bea", "rer")))
        assert secret not in log.getvalue()
        flow.record("log", "INFO", secret)
        flow.record("log", "INFO", "first\n\nlast")
        canonical = "[01:02:03.004Z] child done ready [duration 1.0s]"
        flow.record("log", "INFO", canonical)
        clock[0] = 13.5
        flow.record("end", "failed", "exit 7; continuing")
        assert flow.record("finish", "", "") is False
    lines = log.getvalue().splitlines()
    assert secret not in log.getvalue() + terminal.getvalue()
    assert canonical in lines
    assert lines.count(canonical) == 1
    assert "[11:00:00.000Z] launch/reconcile/pass-1/example failed exit 7; continuing [duration 3.5s]" in lines
    assert lines[-1] == (
        "[11:00:00.000Z] launch warning maintenance finished with warnings; launch continues [duration 3.5s]"
    )
    assert all(line.count("[elapsed ") + line.count("[duration ") == 1 for line in lines)
    if interactive:
        assert terminal.getvalue()
        assert all(line in lines for line in terminal.getvalue().splitlines())
        assert "first" not in terminal.getvalue(), "child diagnostics stay in the setup log"
    else:
        assert terminal.getvalue() == ""


@pytest.mark.parametrize("records", [
    [("unknown", "", "")],
    [("end", "done", "")],
    [("begin", "1", "one"), ("begin", "2", "two")],
    [("begin", "1", "one"), ("finish", "", "")],
])
def test_shell_progress_rejects_invalid_phase_transitions(records):
    import io

    from update_telemetry.shell import ShellProgress

    flow = ShellProgress(io.StringIO(), io.StringIO())
    with flow.root:
        try:
            with pytest.raises(ValueError):
                for record in records:
                    flow.record(*record)
        finally:
            if flow.action is not None:
                error = ValueError("synthetic invalid phase")
                flow.action.__exit__(ValueError, error, None)


def test_shell_progress_cli_uses_one_process_and_rejects_parent_loss(tmp_path):
    events = tmp_path / "events"
    ready = tmp_path / "ready"
    log = tmp_path / "setup.log"
    records = [
        ("status", "INFO", "preparing"),
        ("begin", "1", "reconcile/example"),
        ("log", "INFO", "x" * 70000),
        ("log", "INFO", "non-ascii " + "".join(map(chr, (0xe9, 0x3bb, 0x4e2d)))),
        ("end", "done", "exit 0"),
        ("finish", "", ""),
    ]
    events.write_bytes(b"".join(
        field.encode("utf-8") + b"\0" for record in records for field in record
    ))
    command = [
        getattr(sys, "_base_executable", sys.executable), "-m", "update_telemetry.shell",
        "--events", str(events), "--ready", str(ready),
        "--log", str(log), "--parent", str(os.getpid()), "--interactive", "0",
    ]
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    environment = dict(os.environ, PYTHONPATH=str(LIB / "src"))
    result = subprocess.run(command, env=environment, capture_output=True, timeout=10, **flags)
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b""
    assert ready.read_text() == "finished\n"
    rendered = log.read_text(encoding="utf-8")
    assert "x" * 70000 in rendered
    assert records[3][2] in rendered
    assert "done exit 0 [duration " in rendered

    log.unlink()
    command[command.index("--parent") + 1] = "-1"
    lost = subprocess.run(command, env=environment, capture_output=True, timeout=10, **flags)
    assert lost.returncode == 1
    assert lost.stdout == b""
    assert ready.with_name(ready.name + ".failure").read_text() == "parent-exited\n"


@pytest.mark.parametrize("code", [0, 7, 143])
def test_shell_observer_cli_keeps_native_exit_frames_and_redaction(tmp_path, code):
    log = tmp_path / "setup.log"
    canonical = "[01:02:03.004Z] child done ready [duration 1.0s]"
    secret = "-".join(("synthetic", "observer", "credential"))
    producer = (
        "import sys; "
        f"print({canonical!r}); print(''.join(('Bea','rer'))); print({secret!r}); "
        "print('diagnostic',file=sys.stderr); sys.stdout.write('partial-tail'); "
        f"sys.exit({code})"
    )
    result = subprocess.run(
        [
            getattr(sys, "_base_executable", sys.executable), "-m", "update_telemetry.shell",
            "observe", "--log", str(log), "--", sys.executable, "-I", "-c", producer,
        ],
        env=dict(os.environ, PYTHONPATH=str(LIB / "src")),
        capture_output=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == code, result.stderr
    assert result.stdout == result.stderr == b""
    report = log.read_text(encoding="utf-8")
    assert secret not in report
    assert report.splitlines().count(canonical) == 1
    assert "diagnostic [elapsed " in report
    assert "partial-tail [elapsed " in report
    state = "failed" if code else "done"
    assert f"launch/installer {state} Installer update {state} (exit {code})" in report
    assert (
        "continuing with existing version" if code else "launcher changes apply on the next launch"
    ) in report
    assert report.count("[duration ") == 2  # Canonical child plus the observer's completion.


@pytest.mark.parametrize("failure", ["missing-command", "spawn", "sink"])
def test_shell_observer_cli_reports_startup_failures(tmp_path, failure):
    log = tmp_path / "setup.log"
    if failure == "sink":
        log = tmp_path / "missing-directory" / "setup.log"
    command = [] if failure == "missing-command" else [str(tmp_path / "missing-executable")]
    result = subprocess.run(
        [
            getattr(sys, "_base_executable", sys.executable), "-m", "update_telemetry.shell",
            "observe", "--log", str(log), "--", *command,
        ],
        env=dict(os.environ, PYTHONPATH=str(LIB / "src")),
        capture_output=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == (2 if failure == "missing-command" else 1)
    assert result.stdout == b""
    if failure == "spawn":
        report = log.read_text(encoding="utf-8")
        assert "failed Installer observation failed" in report
        assert "Installer update done" not in report
    else:
        assert result.stderr
        assert not log.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal exit contract")
def test_shell_observer_keeps_native_signal_exit(tmp_path):
    import io
    import signal

    from update_telemetry.shell import observe_command

    log = io.StringIO()
    code = observe_command(log, [
        sys.executable, "-I", "-c",
        "import os,signal; os.kill(os.getpid(),signal.SIGTERM)",
    ])
    assert code == 128 + signal.SIGTERM
    assert f"Installer update failed (exit {code})" in log.getvalue()


def test_shell_action_clock_excludes_queued_output_drain(tmp_path, monkeypatch):
    import io
    import threading
    import time

    from update_telemetry import shell

    clock = [10.0]
    blocked = threading.Event()
    release = threading.Event()
    captured = threading.Event()
    errors = []
    events, ready = tmp_path / "events", tmp_path / "ready"
    events.write_bytes(b"")

    def monotonic():
        value = clock[0]
        if value == 12.0:
            captured.set()
        return value

    class SlowSink(io.StringIO):
        def write(self, text):
            if "queued-diagnostic" in text:
                blocked.set()
                assert release.wait(5), "test did not release its output sink"
            return super().write(text)

    sink = SlowSink()
    progress_type = shell.ShellProgress
    monkeypatch.setattr(
        shell, "ShellProgress",
        lambda *a, **kw: progress_type(*a, **kw, monotonic=monotonic),
    )

    def append(*record):
        with events.open("ab") as target:
            target.write(b"".join(field.encode() + b"\0" for field in record))

    def run():
        try:
            shell.render(events, ready, sink, io.StringIO(), parent=os.getppid(), interactive=False)
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        append("begin", "1", "native-action")
        deadline = time.monotonic() + 5
        while (not ready.exists() or ready.read_text() != "1\n") and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.read_text() == "1\n"
        append("log", "INFO", "queued-diagnostic")
        assert blocked.wait(5)
        clock[0] = 12.0
        append("end", "done", "exit 0")
        append("finish", "", "")
        assert captured.wait(2), "native completion clock waited for the blocked output sink"
    finally:
        clock[0] = 100.0
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert errors == []
    assert "native-action done exit 0 [duration 2.0s]" in sink.getvalue()


@pytest.mark.skipif(
    not hasattr(os, "pidfd_open"), reason="Linux identity-bound grandchild cleanup",
)
@pytest.mark.parametrize("blocked", ["begin", "status", "provider"])
def test_shell_parent_loss_exits_while_terminal_pipe_is_blocked(tmp_path, blocked):
    import select
    import signal
    import time

    events, ready = tmp_path / "events", tmp_path / "ready"
    log, pid_file, exit_gate = tmp_path / "setup.log", tmp_path / "pid", tmp_path / "parent-exit"
    provider_entered = tmp_path / "provider-entered"
    events.write_bytes(b"")
    arguments = [
        "-m", "update_telemetry.shell", "--events", str(events), "--ready", str(ready),
        "--log", str(log), "--parent", "PARENT", "--interactive", "1",
    ]
    if blocked == "provider":
        entry = (
            "import sys\nfrom pathlib import Path\nfrom update_telemetry import shell\n"
            "def unavailable(name):\n"
            f"    Path({str(provider_entered)!r}).write_text('entered')\n"
            "    raise ModuleNotFoundError('synthetic unavailable provider')\n"
            "shell.importlib.import_module=unavailable\n"
            "sys.exit(shell.main())\n"
        )
        arguments = ["-c", entry, *arguments[2:]]
    controller = tmp_path / "controller.py"
    controller.write_text(
        "import os,subprocess,sys,time\nfrom pathlib import Path\n"
        + (
            "os.set_blocking(2,False)\n"
            "try:\n"
            "    for size in (4096,1):\n"
            "        try:\n"
            "            while True: os.write(2,b'x'*size)\n"
            "        except BlockingIOError: pass\n"
            "finally: os.set_blocking(2,True)\n"
            "os.environ['WORKTREE_LAUNCH_ID']='launch-fixture'\n"
            if blocked == "provider" else ""
        )
        + f"arguments={arguments!r}\n"
        "arguments[arguments.index('PARENT')]=str(os.getpid())\n"
        "child=subprocess.Popen([sys.executable,*arguments],"
        "stdout=subprocess.DEVNULL,stderr=sys.stderr)\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "deadline=time.monotonic()+15\n"
        f"while not Path({str(exit_gate)!r}).exists() and time.monotonic()<deadline: time.sleep(.01)\n"
    )
    reader, writer = os.pipe()
    parent = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), str(controller)],
        env=dict(os.environ, PYTHONPATH=str(LIB / "src")),
        stdout=subprocess.DEVNULL, stderr=writer,
    )
    os.close(writer)
    identity = None
    try:
        deadline = time.monotonic() + 5
        started = provider_entered if blocked == "provider" else ready
        while (not pid_file.exists() or not started.exists()) and time.monotonic() < deadline:
            time.sleep(.01)
        assert pid_file.exists() and started.exists(), "renderer did not start"
        identity = os.pidfd_open(int(pid_file.read_text()))
        if blocked == "provider":
            assert not ready.exists(), "unavailable-provider warning did not block before readiness"
        else:
            message = "blocked-output-" + "x" * (1024 * 1024)
            record = ("begin", "1", message) if blocked == "begin" else ("status", "INFO", message)
            with events.open("ab") as target:
                target.write(b"".join(field.encode() + b"\0" for field in record))
                if blocked == "status":
                    target.write(b"finish\0\0\0")
            deadline = time.monotonic() + 5
            while log.stat().st_size < len(message) and time.monotonic() < deadline:
                time.sleep(.01)
            assert log.stat().st_size >= len(message), "renderer did not enter its terminal write"
        assert not select.select([identity], [], [], 0)[0]
        exit_gate.write_text("exit")
        assert parent.wait(timeout=5) == 0
        # Keep the pipe's reader open and deliberately never consume it.
        assert select.select([identity], [], [], 5)[0], "blocked renderer survived parent loss"
        assert ready.with_name(ready.name + ".failure").read_text() == "parent-exited\n"
    finally:
        exit_gate.write_text("exit")
        if identity is not None:
            if not select.select([identity], [], [], 0)[0]:
                signal.pidfd_send_signal(identity, signal.SIGKILL)
            os.close(identity)
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=5)
        os.close(reader)


@pytest.mark.guard
def test_human_operation_clocks_nesting_and_outcomes():
    import io
    from datetime import datetime, timezone

    from update_telemetry.human import HumanOperation

    wall = [datetime(2026, 1, 1, 12, 0, 1, 120000, tzinfo=timezone.utc)]
    clock = [10.0]
    stream = io.StringIO()
    with HumanOperation("update", stream=stream, wall=lambda: wall[0],
                        monotonic=lambda: clock[0]) as flow:
        clock[0] = 13.1
        # Wall time goes backwards and then forwards; elapsed remains monotonic.
        wall[0] = wall[0].replace(hour=11)
        flow.progress("resolving\n\n")
        with HumanOperation("agent-example") as child:
            clock[0] = 14.3
            wall[0] = wall[0].replace(hour=15)
            child.complete("current")
        flow.progress("")
        flow.complete("skipped")
    assert stream.getvalue().splitlines() == [
        "[12:00:01.120Z] update starting [elapsed 0.0s]",
        "[11:00:01.120Z] update resolving [elapsed 3.1s]",
        "[11:00:01.120Z] update [elapsed 3.1s]",
        "[11:00:01.120Z] update/agent-example starting [elapsed 0.0s]",
        "[15:00:01.120Z] update/agent-example current [duration 1.2s]",
        "[15:00:01.120Z] update [elapsed 4.3s]",
        "[15:00:01.120Z] update skipped [duration 4.3s]",
    ]


@pytest.mark.guard
def test_human_legacy_progress_uses_one_state_vocabulary_without_changing_outcomes():
    import io
    from datetime import datetime, timezone

    from update_telemetry.human import HumanOperation

    sink = io.StringIO()
    wall = datetime(2026, 1, 1, 12, 0, 1, 120000, tzinfo=timezone.utc)
    canonical = "[01:02:03.004Z] child warning [WARN] retained [elapsed 2.0s]"
    with HumanOperation("update", stream=sink, wall=lambda: wall, monotonic=lambda: 10.0) as flow:
        flow.progress("  [OK] ready\n  [SKIP] unchanged\n  [WARN] notice\n  [FAIL] bad\n  ...    resolving")
        flow.progress("plain after failure")
        flow.progress("  [MAYBE] literal")
        flow.progress("embedded [OK] literal")
        flow.progress("  [OK] explicit owner", state="warning")
        flow.progress(canonical)
        flow.complete("done", "exit 0")
    bodies = [
        "starting", "done ready", "skipped unchanged", "warning notice",
        "failed bad", "running resolving", "plain after failure",
        "  [MAYBE] literal", "embedded [OK] literal", "warning   [OK] explicit owner",
    ]
    assert sink.getvalue().splitlines() == [
        *(f"[12:00:01.120Z] update {body} [elapsed 0.0s]" for body in bodies),
        canonical,
        "[12:00:01.120Z] update done exit 0 [duration 0.0s]",
    ]


@pytest.mark.guard
def test_human_completion_duration_excludes_multiline_sink_delay():
    import io

    from update_telemetry.human import HumanOperation

    clock = [10.0]

    class SlowSink(io.StringIO):
        def write(self, text):
            written = super().write(text)
            clock[0] += 1
            return written

    sink = SlowSink()
    with HumanOperation("update", stream=sink, monotonic=lambda: clock[0]) as flow:
        clock[0] = 12.0
        flow.complete("done", "first\nsecond")
    assert all(line.endswith("[duration 2.0s]") for line in sink.getvalue().splitlines()[-2:])


@pytest.mark.guard
@pytest.mark.parametrize("kind", ["plain", "state", "complete"])
@pytest.mark.parametrize("separator", ["\n", "\r\n"])
@pytest.mark.parametrize("scheme_parts", [("Bea", "rer"), ("Ba", "sic")])
def test_human_multiline_credentials_are_redacted_before_splitting(kind, separator, scheme_parts):
    import io

    from update_telemetry.human import HumanOperation

    scheme = "".join(scheme_parts)
    credential = "-".join(("synthetic", "multiline", "credential"))
    message = separator.join((scheme, credential))
    assert credential not in ut.redact(message)
    sink = io.StringIO()
    with HumanOperation("update", stream=sink) as operation:
        if kind == "complete":
            operation.complete("failed", message)
        else:
            operation.progress(message, state="warning" if kind == "state" else None)
    assert credential not in sink.getvalue()
    assert all(line.startswith("[") for line in sink.getvalue().splitlines())


@pytest.mark.guard
@pytest.mark.parametrize("state", [None, "warning"])
def test_human_multiline_redaction_keeps_canonical_envelopes(state):
    import io

    from update_telemetry.human import HumanOperation

    scheme = "Bea" + "rer"
    credential = "-".join(("synthetic", "framed", "credential"))
    header = "Author" + "ization"
    framed = f"[12:00:01.120Z] update/plugin {header}: {scheme} {credential} [elapsed 3.1s]"
    sink = io.StringIO()
    with HumanOperation("update", stream=sink) as operation:
        operation.progress("before\n" + framed + "\nafter", state=state)
    lines = sink.getvalue().splitlines()
    nested = [line for line in lines if line.startswith("[12:00:01.120Z] update/plugin ")]
    assert len(nested) == 1
    assert nested[0].endswith("[elapsed 3.1s]")
    assert credential not in sink.getvalue()


@pytest.mark.guard
def test_human_native_stream_redacts_multiline_credentials(tmp_path):
    import io

    from update_telemetry.human import HumanOperation, native_output

    scheme = "Bea" + "rer"
    credential = "-".join(("synthetic", "native", "credential"))

    class Sink(io.StringIO):
        def write(self, text):
            if credential in text:
                raise AssertionError("unredacted credential reached the sink")
            return super().write(text)

    sink = Sink()
    messages = [
        (scheme, credential),
        ("Ba" + "sic", credential),
        ("Author" + "ization", ": " + credential),
        ("http.extraheader", "= " + credential),
        (scheme + "\n", credential),
    ]
    for first, second in messages:
        assert credential not in ut.redact(first + "\n" + second)
    producer = "".join(
        f"print({first!r}, flush=True)\nprint({second!r}, flush=True)\n"
        for first, second in messages
    ) + f"import sys; sys.stdout.write({scheme!r})"
    with HumanOperation("update/installer", stream=sink):
        with native_output() as fd:
            result = subprocess.run(
                [sys.executable, "-I", "-c", producer], stdout=fd, stderr=fd,
                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    assert result.returncode == 0
    assert credential not in sink.getvalue()
    assert "human_output_continuation_probe" not in sink.getvalue()


@pytest.mark.guard
def test_human_operation_redacts_before_sink_and_preserves_canonical_records(monkeypatch):
    import io

    from update_telemetry.human import HumanOperation, current_operation

    # Human lines never append telemetry or acquire its persistence lock.
    monkeypatch.setattr(run_mod, "append_line",
                        lambda *a: pytest.fail("per-line telemetry write"))
    stream = io.StringIO()
    with HumanOperation("update", stream=stream) as flow:
        nested = "[12:00:01.120Z] update/plugin running [elapsed 3.1s]"
        flow.progress(nested)
        nested_status = nested.replace("running", "current")
        flow.progress(nested_status, state="done")
        framed_secret = (
            "[12:00:01.120Z] update/plugin "
            "https://user:private@example.test/a [elapsed 3.1s]"
        )
        flow.progress(framed_secret)
        run_mod._stderr("telemetry diagnostic")
        flow.progress("https://user:private@example.test/a\nnext")
        assert "private" not in stream.getvalue()
        with pytest.raises(ValueError, match="failed"):
            with HumanOperation("activation"):
                raise ValueError("failed")
        flow.progress("continuing", state="warning")
        flow.complete("failed", "exit 23")
    lines = stream.getvalue().splitlines()
    assert lines.count(nested) == 1
    assert lines.count(nested_status) == 1
    assert any("update telemetry diagnostic [elapsed " in line for line in lines)
    assert any("activation failed ValueError: failed [duration " in line for line in lines)
    assert "warning continuing [elapsed " in lines[-2]
    assert "failed exit 23 [duration " in lines[-1]
    assert current_operation() is None


def test_human_native_output_is_live_redacted_and_keeps_exit_code(tmp_path):
    import io

    from update_telemetry.human import HumanOperation, native_output

    release = tmp_path / "release"

    class Sink(io.StringIO):
        def write(self, text):
            result = super().write(text)
            if "first child line" in text:
                release.write_text("continue", encoding="utf-8")
            assert "private" not in text, "redaction precedes the display sink"
            return result

    stream = Sink()
    producer = (
        "import pathlib,sys,time; "
        "print('first child line', flush=True); "
        f"p=pathlib.Path({str(release)!r}); "
        "deadline=time.monotonic()+5\n"
        "while not p.exists() and time.monotonic()<deadline: time.sleep(.01)\n"
        "assert p.exists(), 'output was buffered until process exit'\n"
        "print('https://user:private@example.test/a', file=sys.stderr, flush=True)\n"
        "sys.exit(23)\n"
    )
    with HumanOperation("update/installer", stream=stream) as operation:
        with native_output() as fd:
            result = subprocess.run(
                [sys.executable, "-I", "-c", producer], stdout=fd, stderr=fd,
                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        operation.complete("failed", f"exit {result.returncode}")
    assert result.returncode == 23
    lines = stream.getvalue().splitlines()
    child = [line for line in lines if "first child line" in line or "example.test" in line]
    assert len(child) == 2
    assert all("[elapsed " in line and "[duration " not in line for line in child)


@pytest.mark.guard
def test_human_output_keeps_json_stdout_clean(capsys):
    from agent_worktrees import output
    from update_telemetry.human import HumanOperation

    with output.capture_json_output() as protocol:
        with HumanOperation("update"):
            output.info("human detail\nanother detail")
            output.warn("https://user:private@example.test/a")
            output._json_output({"ok": True})
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "private" not in captured.err
    assert "human detail [elapsed " in captured.err
    assert "another detail [elapsed " in captured.err
    assert json.loads(protocol.getvalue()) == {"version": 1, "ok": True}


@pytest.mark.guard
def test_human_broken_sink_and_thread_start_restore_context_and_close_pipes(monkeypatch):
    import io

    from update_telemetry import human

    class Broken(io.StringIO):
        def write(self, text):
            raise OSError("closed human sink")

    with pytest.raises(OSError, match="closed human sink"):
        with human.HumanOperation("update", stream=Broken()):
            pytest.fail("broken sink must fail before entering")
    assert human.current_operation() is None
    descriptors = []
    pipe = os.pipe

    def tracked_pipe():
        pair = pipe()
        descriptors.extend(pair)
        return pair

    def refused(thread):
        raise RuntimeError("thread startup refused")

    monkeypatch.setattr(human.os, "pipe", tracked_pipe)
    monkeypatch.setattr(human.threading.Thread, "start", refused)
    with human.HumanOperation("update", stream=io.StringIO()):
        with pytest.raises(RuntimeError, match="thread startup refused"):
            with human.native_output():
                pytest.fail("relay startup must not enter the child scope")
    assert human.current_operation() is None
    assert len(descriptors) == 2
    for fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.parametrize("owner", ["human", "shell-observer"])
def test_human_relay_finishes_before_detached_descendant_eof(tmp_path, owner):
    import io

    from update_telemetry.human import HumanOperation, native_output

    release = tmp_path / "release"
    done = tmp_path / "done"
    descendant = (
        "import os,pathlib,time; "
        f"release=pathlib.Path({str(release)!r}); done=pathlib.Path({str(done)!r}); "
        "deadline=time.monotonic()+5\n"
        "while not release.exists() and time.monotonic()<deadline: time.sleep(.01)\n"
        "done.write_text('finished',encoding='ascii'); os._exit(0)\n"
    )
    producer = (
        "import subprocess,sys; "
        f"subprocess.Popen([sys.executable,'-I','-c',{descendant!r}],"
        "stdout=sys.stdout,stderr=sys.stderr,"
        f"creationflags={getattr(subprocess, 'CREATE_NO_WINDOW', 0)}); "
        "print('direct child finished',flush=True)"
    )
    stream = io.StringIO()
    try:
        if owner == "shell-observer":
            from update_telemetry.shell import observe_command

            code = observe_command(stream, [sys.executable, "-I", "-c", producer])
        else:
            with HumanOperation("update", stream=stream):
                with native_output() as fd:
                    result = subprocess.run(
                        [sys.executable, "-I", "-c", producer], stdout=fd, stderr=fd,
                        timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            code = result.returncode
        assert code == 0
        assert "direct child finished" in stream.getvalue()
        assert not done.exists(), "relay waited for descendant EOF, not direct-child completion"
    finally:
        release.write_text("continue", encoding="ascii")
        deadline = time.monotonic() + 5
        while not done.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert done.exists(), "owned fixture descendant did not finish"


@pytest.fixture
def telemetry_env(tmp_path):
    return {ut.ENV_HOME: str(tmp_path / "home")}


def _schema(name: str) -> dict:
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


_TYPES = {
    "object": dict, "array": list, "string": str, "integer": int,
    "boolean": bool, "null": type(None),
}


def _validate(value, schema: dict, path: str = "$") -> list[str]:
    """Minimal JSON-Schema subset (type/const/enum/required/properties/items)."""
    errors: list[str] = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in enum")
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = any(
            isinstance(value, _TYPES[k]) and not (k == "integer" and isinstance(value, bool))
            for k in kinds
        )
        if not ok:
            return [*errors, f"{path}: {type(value).__name__} is not {kinds}"]
    if isinstance(value, str) and len(value) > schema.get("maxLength", len(value)):
        errors.append(f"{path}: too long")
    if isinstance(value, dict):
        errors += [f"{path}: missing {k}" for k in schema.get("required", []) if k not in value]
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                errors += _validate(item, props[key], f"{path}.{key}")
            elif extra is False:
                errors.append(f"{path}: unexpected {key}")
            elif isinstance(extra, dict):
                errors += _validate(item, extra, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors += _validate(item, schema["items"], f"{path}[{index}]")
    return errors


def _status(telemetry_env) -> dict:
    home = Path(telemetry_env[ut.ENV_HOME])
    return json.loads((home / "update-status.json").read_text("utf-8"))


@pytest.mark.guard
def test_owner_vs_participant_env(telemetry_env):
    owner = ut.Run.from_env_or_new("manager", environ=telemetry_env)
    assert owner.is_owner and owner.enabled
    assert telemetry_env[ut.ENV_RUN_ID] == owner.run_id
    assert Path(telemetry_env[ut.ENV_EVENTS]).is_absolute()
    assert telemetry_env[ut.ENV_OWNER] == f"manager:{os.getpid()}"
    assert _status(telemetry_env)["run"]["outcome"] == ut.IN_PROGRESS

    child = ut.Run.from_env_or_new("engine", environ=dict(telemetry_env))
    assert not child.is_owner
    assert child.run_id == owner.run_id
    assert child.events_path == owner.events_path
    child.target("runtime_reconcile", "agent-x@copilot-extensions", ut.VERIFIED_CURRENT)
    assert child.finish() == 0

    assert owner.finish() == 0
    assert not any(key in telemetry_env for key in ENV_KEYS), "owner restores the environment"
    events, errors = ut.read_events(owner.events_path)
    assert errors == 0
    assert {e["proc"] for e in events} == {"manager", "engine"}
    status = _status(telemetry_env)
    assert status["run"]["outcome"] == ut.VERIFIED_CURRENT
    assert "agent-x@copilot-extensions" in status["plugins"]
    assert status["last_success"]["run_id"] == owner.run_id


def test_timeout_maps_to_timeout(telemetry_env):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    with pytest.raises(subprocess.TimeoutExpired):
        with run.phase("runtime_reconcile", action="install.sh update"):
            raise subprocess.TimeoutExpired(["install.sh"], 5)
    end = [e for e in ut.read_events(run.events_path)[0] if e["event"] == "end"][-1]
    assert end["outcome"] == ut.TIMEOUT
    assert end["error"]["code"] == "timeout"
    assert run.finish(ut.TIMEOUT) == 6


@pytest.mark.guard
def test_permission_error_has_path_op(telemetry_env, tmp_path):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    denied = str(tmp_path / "owned-by-someone-else" / "file.dll")
    with pytest.raises(PermissionError):
        with run.phase("payload_refresh", action="copy"):
            raise PermissionError(errno.EACCES, "Permission denied", denied)
    end = [e for e in ut.read_events(run.events_path)[0] if e["event"] == "end"][-1]
    assert end["outcome"] == ut.COMMAND_FAILED
    assert end["error"]["code"] == ut.PERMISSION_DENIED
    assert end["error"]["path"] == denied
    assert end["error"]["op"] == "copy"
    assert run.finish(ut.COMMAND_FAILED, error=end["error"]) == 1
    fix = _status(telemetry_env)["last_failure"]["fix"]
    assert "permissions" in fix and "close" not in fix.lower()


def _os_error(errno_value, *, winerror=None, cls=OSError):
    exc = cls(errno_value, "simulated", "/some/path")
    if winerror is not None:
        exc.winerror = winerror
    return exc


@pytest.mark.parametrize(("exc", "outcome", "code"), [
    (_os_error(errno.EIO), ut.COMMAND_FAILED, ut.IO_ERROR),
    (_os_error(errno.EACCES, cls=PermissionError), ut.COMMAND_FAILED, ut.PERMISSION_DENIED),
    (_os_error(errno.EPERM, cls=PermissionError), ut.COMMAND_FAILED, ut.PERMISSION_DENIED),
    (_os_error(errno.EACCES, winerror=5), ut.COMMAND_FAILED, ut.PERMISSION_DENIED),
    (_os_error(errno.EACCES, winerror=32), ut.BLOCKED_BY_LOCK, ut.SHARING_VIOLATION),
    (_os_error(errno.EACCES, winerror=33), ut.BLOCKED_BY_LOCK, "lock_violation"),
    (ut.LockTimeout("could not lock x"), ut.BLOCKED_BY_LOCK, ut.LOCK_TIMEOUT),
    (_os_error(errno.ENOENT), ut.COMMAND_FAILED, f"os_error_{errno.ENOENT}"),
], ids=["posix-eio", "posix-eacces", "posix-eperm", "win-access-denied",
        "win-sharing-violation", "win-lock-violation", "lock-timeout", "enoent"])
@pytest.mark.guard
def test_os_error_classification_needs_contention_evidence(exc, outcome, code):
    actual, error = ut.classify_exception(exc)
    assert (actual, error["code"]) == (outcome, code)


@pytest.mark.guard
def test_only_contention_evidence_is_blocked_by_lock():
    assert ut.outcome_for_installer_exit(75)[0] == ut.BLOCKED_BY_LOCK
    assert "close" not in ut.outcomes.fix_for(ut.COMMAND_FAILED, None, ut.IO_ERROR).lower()


_LOCKER = """
import pathlib
import sys
sys.path.insert(0, sys.argv[1])
import update_telemetry as ut
from update_telemetry import run
try:
    with run.file_lock(pathlib.Path(sys.argv[2]), 0.2):
        print("acquired")
except ut.LockTimeout:
    print("lock_timeout")
"""


def test_file_lock_timeout_is_lock_timeout(tmp_path):
    lock = tmp_path / "held.lock"
    with run_mod.file_lock(lock, 1.0):
        child = subprocess.run(
            [sys.executable, "-c", _LOCKER, str(LIB / "src"), str(lock)],
            capture_output=True, text=True, timeout=60, check=False,
        )
    assert child.stdout.strip() == "lock_timeout", child.stderr


@pytest.mark.guard
def test_keyboard_interrupt_is_interrupted():
    outcome, error = ut.classify_exception(KeyboardInterrupt())
    assert outcome == ut.COMMAND_FAILED
    assert ut.exit_code_for(outcome, error["code"]) == 130


@pytest.mark.guard
def test_redaction(telemetry_env):
    pat = "gh" + "p_" + "Q" * 36
    fine = "github" + "_pat_" + "Z" * 40
    scheme = "Bea" + "rer"
    header_value = scheme + " " + "s3cr3tVALUE" * 3
    texts = [
        "-c http.extraheader=AUTHORIZATION: " + header_value,
        "Authorization: " + header_value,
        scheme + " " + "abcDEF123456789xyz",
        "token " + pat,
        "fine-grained " + fine,
        "https://user:" + "pa55" + "word@example.com/repo.git",
        "https://" + "t0kenONLY" + "value@example.com/repo.git",
        "Ba" + "sic " + "YTpi",
    ]
    redacted = [ut.redact(t) for t in texts]
    leaked = [r for r in redacted if "s3cr3tVALUE" in r or "Q" * 20 in r or "Z" * 20 in r
              or "abcDEF123456789xyz" in r or "pa55word" in r or "t0kenONLY" in r
              or "YTpi" in r]
    assert not leaked
    assert ut.redact("https://example.com/a@b") == "https://example.com/a@b"
    assert ut.redact("plain message") == "plain message"

    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.emit("payload_refresh", "run", "info", argv=["git", texts[0]], action=texts[1],
             error={"code": "x", "message": texts[3]}, details={"note": texts[4]})
    run.finish()
    raw = run.events_path.read_text(encoding="utf-8")
    assert "s3cr3tVALUE" not in raw
    assert ("Q" * 20) not in raw
    assert ("Z" * 20) not in raw


_APPENDER = """
import sys
sys.path.insert(0, sys.argv[1])
import update_telemetry as ut
run = ut.Run.from_env_or_new(sys.argv[2])
for i in range(500):
    run.emit("runtime_reconcile", "run", "info", details={"i": i, "pad": "x" * 200})
"""


def test_two_process_appends_parse(telemetry_env):
    owner = ut.Run.from_env_or_new("manager", environ=telemetry_env)
    child_env = {**os.environ, **telemetry_env}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _APPENDER, str(LIB / "src"), proc], env=child_env
        )
        for proc in ("engine", "installer")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    events, errors = ut.read_events(owner.events_path)
    assert errors == 0
    infos = [e for e in events if e["event"] == "info"]
    assert len(infos) == 1000
    for proc in ("engine", "installer"):
        seqs = [e["seq"] for e in infos if e["proc"] == proc]
        assert seqs == sorted(seqs) and len(seqs) == 500
    owner.finish()


def _target(component, outcome, required=True, phase="runtime_reconcile"):
    return {"v": 1, "ts": "2026-01-01T00:00:00.000Z", "run_id": "r", "seq": 1, "pid": 1,
            "proc": "engine", "phase": phase, "component": component, "event": "end",
            "outcome": outcome, "details": {"required": required}}


@pytest.mark.guard
def test_fold_precedence():
    order = [ut.VERIFIED_CURRENT, ut.REQUIRES_RESTART, ut.IN_PROGRESS,
             ut.CONFIGURATION_LIMITATION, ut.BLOCKED_BY_LOCK, ut.AUTH_REQUIRED,
             ut.TIMEOUT, ut.COMMAND_FAILED]
    assert sorted(order, key=ut.SEVERITY.__getitem__) == order
    for lower, higher in itertools.pairwise(order):
        events = [_target("a@m", higher), _target("b@m", lower)]
        assert ut.run_outcome(ut.fold_targets(events)) == higher
    events = [
        _target("a@m", ut.VERIFIED_CURRENT),
        _target("b@m", ut.COMMAND_FAILED, required=False),
        _target("c@m", ut.SKIPPED),
        _target("d@m", ut.REQUIRES_RESTART),
    ]
    status = ut.fold(events, run={"id": "r", "owner": "engine:1"})
    assert status["run"]["outcome"] == ut.REQUIRES_RESTART
    assert status["run"]["exit_code"] == 0
    assert status["restart_required"] is True
    assert [a["component"] for a in status["advisories"]] == ["b@m"]
    assert status["plugins"]["c@m"]["outcome"] == ut.SKIPPED
    same = [_target("a@m", ut.VERIFIED_CURRENT, phase="payload_refresh"),
            _target("a@m", ut.TIMEOUT)]
    assert ut.fold_targets(same)["a@m"]["outcome"] == ut.TIMEOUT


@pytest.mark.guard
def test_exit_code_table():
    assert ut.exit_code_for(ut.VERIFIED_CURRENT) == 0
    assert ut.exit_code_for(ut.REQUIRES_RESTART) == 0
    assert ut.exit_code_for(ut.COMMAND_FAILED) == 1
    assert ut.EXIT_USAGE == 2
    assert ut.exit_code_for(ut.CONFIGURATION_LIMITATION) == 3
    assert ut.exit_code_for(ut.AUTH_REQUIRED) == 4
    assert ut.exit_code_for(ut.BLOCKED_BY_LOCK) == 5
    assert ut.exit_code_for(ut.TIMEOUT) == 6
    assert ut.exit_code_for(ut.COMMAND_FAILED, ut.INTERRUPTED) == 130
    assert ut.outcome_for_installer_exit(0) == (ut.VERIFIED_CURRENT, None)
    assert ut.outcome_for_installer_exit(75)[0] == ut.BLOCKED_BY_LOCK
    assert ut.outcome_for_installer_exit(76)[0] == ut.COMMAND_FAILED
    assert ut.outcome_for_installer_exit(124)[0] == ut.TIMEOUT
    assert ut.outcome_for_installer_exit(3)[0] == ut.COMMAND_FAILED
    for code in (0, 1, 2, 3, 4, 5, 6, 130):
        outcome, error_code = ut.outcome_for_exit_code(code)
        assert ut.exit_code_for(outcome, error_code) == code
    assert ut.outcome_for_exit_code(2) == (ut.COMMAND_FAILED, ut.USAGE)


@pytest.mark.guard
def test_schema_examples(telemetry_env):
    event_schema, status_schema = _schema("update-event"), _schema("update-status")
    example_event = {"v": 1, "ts": "2026-10-10T04:12:03.512Z",
                     "run_id": "20261010T041200Z-1234-abcd", "seq": 42, "pid": 1234,
                     "proc": "engine", "phase": "runtime_reconcile",
                     "component": "agent-bridge@copilot-extensions", "event": "end",
                     "action": "install.ps1 update", "duration_ms": 17840,
                     "outcome": "verified_current", "changed": True, "exit_code": 0}
    assert _validate(example_event, event_schema) == []
    example_status = json.loads((FIXTURES / "status-example.json").read_text("utf-8"))
    assert _validate(example_status, status_schema) == []

    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.enter("payload_refresh")
    run.target("payload_refresh", "a@copilot-extensions", ut.VERIFIED_CURRENT, changed=True)
    run.enter("runtime_reconcile")
    run.target("runtime_reconcile", "b@copilot-extensions", ut.TIMEOUT, detail="timed out",
               error={"code": "timeout", "message": "timed out"})
    assert run.outcome == ut.TIMEOUT
    assert run.finish() == 6
    events, errors = ut.read_events(run.events_path)
    assert errors == 0
    assert all(_validate(e, event_schema) == [] for e in events)
    status = _status(telemetry_env)
    assert _validate(status, status_schema) == []
    assert [p["phase"] for p in status["run"]["phases"]] == [
        "payload_refresh", "runtime_reconcile"]
    assert status["run"]["phases"][1]["outcome"] == ut.TIMEOUT
    assert status["last_failure"]["outcome"] == ut.TIMEOUT
    assert status["last_failure"]["fix"]


@pytest.mark.guard
def test_golden_fold():
    events, errors = ut.read_events(FIXTURES / "golden-events.jsonl")
    expected = json.loads((FIXTURES / "golden-status.json").read_text("utf-8"))
    run = dict(expected["run"])
    for key in ("outcome", "exit_code", "phases"):
        run.pop(key)
    run["event_parse_errors"] = errors
    previous = {"last_success": expected["last_success"]}
    actual = ut.fold(events, run=run, previous=previous, updated_at=expected["updated_at"])
    assert actual == expected
    assert _validate(actual, _schema("update-status")) == []


@pytest.mark.guard
def test_fail_open_when_home_unwritable(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    telemetry_env = {ut.ENV_HOME: str(blocker / "home")}
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    assert not run.enabled
    run.enter("payload_refresh")
    run.target("payload_refresh", "a@m", ut.TIMEOUT)
    with run.phase("prune"):
        pass
    assert run.finish() == 6
    assert ut.ENV_RUN_ID not in telemetry_env


@pytest.mark.guard
def test_status_write_error_never_raises(telemetry_env, monkeypatch):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(run_mod, "write_json_atomic", boom)
    monkeypatch.setattr(run_mod, "append_line", boom)
    run.target("runtime_reconcile", "a@m", ut.VERIFIED_CURRENT)
    assert run.finish() == 0
    assert ut.ENV_RUN_ID not in telemetry_env


@pytest.mark.guard
def test_persistence_failure_trips_a_per_run_breaker(telemetry_env, monkeypatch):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    appends = []
    status_writes = []

    def broken_append(*_a, **_k):
        appends.append(1)
        raise ut.LockTimeout("could not lock events")

    def broken_status(*_a, **_k):
        status_writes.append(1)
        raise ut.LockTimeout("could not lock status")

    monkeypatch.setattr(run_mod, "append_line", broken_append)
    monkeypatch.setattr(run_mod, "write_json_atomic", broken_status)
    run.enter("payload_refresh")
    for index in range(5):
        run.target("payload_refresh", f"p{index}@m", ut.VERIFIED_CURRENT)
    run.target("runtime_reconcile", "a@m", ut.TIMEOUT)
    assert run.finish() == 6
    assert len(appends) == 1
    assert status_writes == []


@pytest.mark.guard
def test_status_failure_also_trips_the_breaker(telemetry_env, monkeypatch):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    status_writes = []

    def broken_status(*_a, **_k):
        status_writes.append(1)
        raise ut.LockTimeout("could not lock status")

    monkeypatch.setattr(run_mod, "write_json_atomic", broken_status)
    run._write_status(final=False)
    assert not run.enabled
    run.target("runtime_reconcile", "a@m", ut.COMMAND_FAILED)
    assert run.finish() == 1
    assert len(status_writes) == 1


@pytest.mark.guard
def test_credential_shaped_dict_keys_are_redacted(telemetry_env):
    pat = "gh" + "p_" + "K" * 36
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.emit("prune", "run", "info", error={"code": "x", pat: "v"}, details={pat: {pat: 1}})
    run.finish()
    raw = run.events_path.read_text(encoding="utf-8")
    assert ("K" * 20) not in raw
    events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert all(_validate(e, _schema("update-event")) == [] for e in events)


@pytest.mark.guard
def test_truncated_details_are_redacted_before_the_cut(telemetry_env):
    from agent_worktrees import update_events

    secret = "s3cr3t" + "U" * 30
    text = "x" * 150 + "https://user:" + secret + "@example.com/repo.git tail"
    for tail, limit in ((True, 50), (False, 185)):
        assert "U" * 8 in (text[-limit:] if tail else text[:limit])  # a raw cut leaks
        cut = update_events.bounded(text, limit, tail=tail)
        assert "U" * 8 not in cut
    runs = Path(telemetry_env[ut.ENV_HOME]) / "runs"
    for index in range(25):
        (runs / f"20200101T0000{index:02d}Z-1-abcd").mkdir(parents=True)
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.finish()
    names = sorted(p.name for p in runs.iterdir())
    assert len(names) == run_mod.KEEP_RUNS
    assert run.run_id in names
    assert "20200101T000000Z-1-abcd" not in names


@pytest.mark.parametrize("field", [
    "action", "component", "phase", "argv", "details",
    "error.message", "error.path", "error.op", "error.code",
])
@pytest.mark.parametrize("filler", ["x", "\u00e9", "\U0001f600", "\x01"])
@pytest.mark.guard
def test_oversize_event_fits_line_limit(telemetry_env, field, filler):
    huge = filler * 20000
    fields = {"error": {"code": "c", "message": "m", "path": "p", "op": "o"}}
    phase, component = "runtime_reconcile", "a@m"
    if field == "phase":
        phase = huge
    elif field == "component":
        component = huge
    elif field == "argv":
        fields["argv"] = [huge, huge]
    elif field == "details":
        fields["details"] = {"blob": huge}
    elif field.startswith("error."):
        fields["error"][field.split(".", 1)[1]] = huge
    else:
        fields[field] = huge
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.emit(phase, component, "end", outcome=ut.VERIFIED_CURRENT, **fields)
    run.finish()
    raw = run.events_path.read_bytes().splitlines()
    assert all(len(line) + 1 <= run_mod.MAX_LINE for line in raw)
    events = [json.loads(line) for line in raw]
    assert any(e["event"] == "end" and e.get("outcome") == ut.VERIFIED_CURRENT
               and e["run_id"] == run.run_id and e["phase"] != "run" for e in events)


def _record_of_size(size: int) -> dict:
    record = {"v": 1, "event": "info", "action": ""}
    base = len(json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    record["action"] = "a" * (size - base)
    return record


@pytest.mark.guard
def test_line_limit_counts_the_newline():
    exact = _record_of_size(run_mod.MAX_LINE - 1)
    line = run_mod.encode_event(dict(exact))
    assert line == json.dumps(exact, separators=(",", ":"), ensure_ascii=False)
    assert len(line.encode("utf-8")) + 1 == run_mod.MAX_LINE

    over = _record_of_size(run_mod.MAX_LINE)
    line = run_mod.encode_event(dict(over))
    assert len(line.encode("utf-8")) + 1 <= run_mod.MAX_LINE
    assert json.loads(line)["action"] != over["action"]


@pytest.mark.guard
def test_written_lines_never_exceed_the_limit(telemetry_env):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    for pad in range(run_mod.MAX_LINE - 400, run_mod.MAX_LINE + 50, 7):
        run.emit("runtime_reconcile", "a@m", "info", action="x" * pad)
    run.finish()
    data = run.events_path.read_bytes()
    assert b"\r" not in data, "events are written byte-exact (no newline translation)"
    assert all(len(line) <= run_mod.MAX_LINE for line in data.splitlines(keepends=True))


@pytest.mark.parametrize(("outcome", "target", "expected"), [
    (ut.COMMAND_FAILED, None, ut.COMMAND_FAILED),
    (ut.VERIFIED_CURRENT, None, ut.VERIFIED_CURRENT),
    (ut.VERIFIED_CURRENT, ut.TIMEOUT, ut.TIMEOUT),
    (None, ut.BLOCKED_BY_LOCK, ut.BLOCKED_BY_LOCK),
])
@pytest.mark.guard
def test_finish_outcome_reaches_the_open_step(telemetry_env, outcome, target, expected):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.enter("prune")
    if target:
        run.target("prune", "a@m", target)
    run.finish(outcome)
    phases = _status(telemetry_env)["run"]["phases"]
    assert [(p["phase"], p["outcome"]) for p in phases] == [("prune", expected)]


@pytest.mark.guard
def test_explicit_skipped_phase_stays_skipped(telemetry_env):
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    with run.phase("verify") as result:
        result.outcome = ut.SKIPPED
    run.finish()
    assert _status(telemetry_env)["run"]["phases"][0]["outcome"] == ut.SKIPPED


def test_older_overlapping_run_never_overwrites_newer_status(tmp_path):
    home = str(tmp_path / "home")
    run_a = ut.Run.from_env_or_new("engine", environ={ut.ENV_HOME: home})
    time.sleep(0.01)
    run_b = ut.Run.from_env_or_new("engine", environ={ut.ENV_HOME: home})
    assert run_b.is_owner and run_b.run_id != run_a.run_id
    run_b.target("runtime_reconcile", "b@m", ut.VERIFIED_CURRENT)
    assert run_b.finish() == 0
    run_a.target("runtime_reconcile", "a@m", ut.TIMEOUT)
    assert run_a.finish() == 6, "the exit code is unaffected"
    status = _status({ut.ENV_HOME: home})
    assert status["run"]["id"] == run_b.run_id
    assert status["last_success"]["run_id"] == run_b.run_id
    assert status["last_failure"]["run_id"] == run_a.run_id, "A's later completion is kept"


@pytest.mark.guard
def test_newer_run_ordering_tie_breaks_on_run_id():
    started = "2026-01-01T00:00:00.000Z"
    previous = {"run": {"id": "20260101T000000Z-2-bbbb", "started_at": started}}
    assert run_mod._newer_run(previous, "20260101T000000Z-1-aaaa", started) == (
        "20260101T000000Z-2-bbbb")
    assert run_mod._newer_run(previous, "20260101T000000Z-3-cccc", started) is None
    assert run_mod._newer_run(previous, "20260101T000000Z-2-bbbb", started) is None
    assert run_mod._newer_run(None, "x", started) is None


class _BrokenStream:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def write(self, _text):
        raise self.exc

    def flush(self):
        raise self.exc


@pytest.mark.parametrize("exc", [
    BrokenPipeError(32, "Broken pipe"),
    OSError(9, "Bad file descriptor"),
    UnicodeEncodeError("ascii", "\u2713", 0, 1, "unencodable"),
])
@pytest.mark.guard
def test_diagnostics_never_escape_a_broken_stderr(telemetry_env, monkeypatch, exc):
    monkeypatch.setattr(sys, "stderr", _BrokenStream(exc))
    monkeypatch.setattr(run_mod, "_WARNED", False)

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(run_mod, "append_line", boom)
    run = ut.Run.from_env_or_new("engine", environ=telemetry_env)
    run.target("runtime_reconcile", "a@m", ut.TIMEOUT)
    assert run.finish() == 6
    run_mod._stderr("warning: still best-effort")


def test_older_run_completion_is_merged_into_history(tmp_path):
    home = str(tmp_path / "home")
    run_a = ut.Run.from_env_or_new("engine", environ={ut.ENV_HOME: home})
    time.sleep(0.01)
    run_b = ut.Run.from_env_or_new("engine", environ={ut.ENV_HOME: home})
    run_a.target("runtime_reconcile", "a@m", ut.VERIFIED_CURRENT)
    assert run_a.finish() == 0
    status = _status({ut.ENV_HOME: home})
    assert status["run"]["id"] == run_b.run_id
    assert status["run"]["outcome"] == ut.IN_PROGRESS
    assert status["last_success"]["run_id"] == run_a.run_id

    run_b.target("runtime_reconcile", "b@m", ut.TIMEOUT)
    assert run_b.finish() == 6
    status = _status({ut.ENV_HOME: home})
    assert status["run"]["id"] == run_b.run_id
    assert status["last_failure"]["run_id"] == run_b.run_id
    assert status["last_success"]["run_id"] == run_a.run_id


@pytest.mark.guard
def test_older_completion_never_replaces_a_later_one():
    later = {"run_id": "B", "ended_at": "2026-01-01T00:00:10.000Z", "duration_ms": 1}
    previous = {"run": {"id": "B"}, "last_success": later, "last_failure": None}
    mine = {"run": {"id": "A"}, "last_failure": None,
            "last_success": {"run_id": "A", "ended_at": "2026-01-01T00:00:05.000Z"}}
    assert run_mod._merge_completion(previous, mine, "now") is None


@pytest.mark.guard
def test_fold_keeps_the_detail_of_the_worst_event():
    worse = _target("a@m", ut.TIMEOUT)
    worse["details"]["detail"] = "installer timed out"
    later = _target("a@m", ut.VERIFIED_CURRENT, phase="payload_refresh")
    later["details"]["detail"] = "payload refreshed"
    same = _target("a@m", ut.TIMEOUT)
    same["details"]["detail"] = "timed out again"
    assert ut.fold_targets([worse, later])["a@m"]["detail"] == "installer timed out"
    assert ut.fold_targets([worse, later, same])["a@m"]["detail"] == "timed out again"


def _failed(component, outcome, code, message, phase="runtime_reconcile"):
    event = _target(component, outcome, phase=phase)
    event["error"] = {"code": code, "message": message}
    return event


@pytest.mark.guard
def test_fold_remediation_matches_the_summarized_failure():
    timeout = _failed("a@m", ut.TIMEOUT, ut.TIMEOUT, "timed out", phase="payload_refresh")
    denied = _failed("a@m", ut.COMMAND_FAILED, ut.PERMISSION_DENIED,
                     "[Errno 13] Permission denied: 'x'")
    entry = ut.fold_targets([timeout, denied])["a@m"]
    assert (entry["detail"], entry["error_code"]) == (
        "[Errno 13] Permission denied: 'x'", ut.PERMISSION_DENIED)
    status = ut.fold([timeout, denied], run={"id": "r", "owner": "engine:1"},
                     updated_at="2026-01-01T00:00:00.000Z")
    assert "Permission denied" in status["last_failure"]["summary"]
    assert status["last_failure"]["fix"] == ut.outcomes.fix_for(
        ut.COMMAND_FAILED, None, ut.PERMISSION_DENIED)
    assert _validate(status, _schema("update-status")) == []


@pytest.mark.guard
def test_fold_never_pairs_a_worse_event_with_an_older_detail_or_code():
    denied = _failed("a@m", ut.TIMEOUT, ut.PERMISSION_DENIED, "denied earlier")
    worse = _target("a@m", ut.COMMAND_FAILED)
    entry = ut.fold_targets([denied, worse])["a@m"]
    assert "detail" not in entry and "error_code" not in entry


@pytest.mark.guard
def test_fold_run_level_failure_keeps_its_own_remediation():
    # The run's own error (worse than any target) is what the summary reports,
    # so the fix must come from it rather than from a lesser target's code.
    denied = _failed("a@m", ut.CONFIGURATION_LIMITATION, ut.PERMISSION_DENIED, "denied")
    status = ut.fold([denied], run={"id": "r", "owner": "engine:1"}, hint=ut.TIMEOUT,
                     error_code=ut.TIMEOUT, updated_at="2026-01-01T00:00:00.000Z")
    assert status["last_failure"]["summary"] == "run: timeout (timeout)"
    assert status["last_failure"]["fix"] == ut.outcomes.fix_for(ut.TIMEOUT)
    target_led = ut.fold([denied], run={"id": "r", "owner": "engine:1"},
                         hint=ut.CONFIGURATION_LIMITATION, error_code=ut.IO_ERROR,
                         updated_at="2026-01-01T00:00:00.000Z")
    assert target_led["last_failure"]["summary"] == "a@m: configuration_limitation (denied)"
    assert target_led["last_failure"]["fix"] == ut.outcomes.fix_for(
        ut.CONFIGURATION_LIMITATION, None, ut.PERMISSION_DENIED)


@pytest.mark.guard
def test_fold_never_promotes_an_advisory_failure_to_required():
    required = _target("a@m", ut.VERIFIED_CURRENT)
    advisory = _target("a@m", ut.COMMAND_FAILED, required=False, phase="payload_refresh")
    advisory["details"]["detail"] = "inventory refresh failed"
    entry = ut.fold_targets([advisory, required])["a@m"]
    assert entry["required"] is True and entry["outcome"] == ut.VERIFIED_CURRENT
    assert entry["advisory_outcome"] == ut.COMMAND_FAILED
    status = ut.fold([advisory, required], run={"id": "r", "owner": "engine:1"},
                     updated_at="2026-01-01T00:00:00.000Z")
    assert status["run"]["outcome"] == ut.VERIFIED_CURRENT
    assert status["advisories"] == [{"component": "a@m", "outcome": ut.COMMAND_FAILED,
                                     "summary": "inventory refresh failed"}]
    assert _validate(status, _schema("update-status")) == []
