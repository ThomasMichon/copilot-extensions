"""Native Linux provider warnings retain the formatter's parent-loss owner."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

LIB = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux identity-bound child cleanup")
@pytest.mark.parametrize("parent_exit", [False, True])
def test_shell_provider_failure_respects_pipe_and_parent_lifetime(
    tmp_path: Path, parent_exit: bool,
) -> None:
    import select
    import signal

    events, ready, log = tmp_path / "events", tmp_path / "ready", tmp_path / "setup.log"
    pid_file, exit_gate = tmp_path / "pid", tmp_path / "parent-exit"
    entered = tmp_path / "provider-entered"
    events.write_bytes(b"" if parent_exit else b"finish\0\0\0")
    entry = tmp_path / "entry.py"
    entry.write_text(
        "import sys,time\nfrom pathlib import Path\nfrom update_telemetry import shell\n"
        "def unavailable(name):\n"
        f"    Path({str(entered)!r}).write_text('entered')\n"
        + (
            "    while True: time.sleep(.01)\n"
            if parent_exit else "    raise ModuleNotFoundError('synthetic unavailable provider')\n"
        )
        + "shell.importlib.import_module=unavailable\n"
        "sys.exit(shell.main())\n",
        encoding="utf-8",
    )
    controller = tmp_path / "controller.py"
    controller.write_text(
        "import os,subprocess,sys,time\nfrom pathlib import Path\n"
        "os.set_blocking(2,False)\n"
        "try:\n"
        "    for size in (4096,1):\n"
        "        try:\n"
        "            while True: os.write(2,b'x'*size)\n"
        "        except BlockingIOError: pass\n"
        "finally: os.set_blocking(2,True)\n"
        "os.environ['WORKTREE_LAUNCH_ID']='launch-fixture'\n"
        f"child=subprocess.Popen([sys.executable,{str(entry)!r},"
        f"'--events',{str(events)!r},'--ready',{str(ready)!r},'--log',{str(log)!r},"
        "'--parent',str(os.getpid()),'--interactive','0'],"
        "stdout=subprocess.DEVNULL,stderr=sys.stderr)\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "deadline=time.monotonic()+15\n"
        f"while not Path({str(exit_gate)!r}).exists() and time.monotonic()<deadline: time.sleep(.01)\n",
        encoding="utf-8",
    )
    reader, writer = os.pipe()
    parent = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), str(controller)],
        env=dict(os.environ, PYTHONPATH=str(LIB / "src")),
        stdout=subprocess.DEVNULL, stderr=writer,
    )
    os.close(writer)
    identity: int | None = None
    try:
        deadline = time.monotonic() + 5
        while (not pid_file.exists() or not entered.exists()) and time.monotonic() < deadline:
            time.sleep(.01)
        assert pid_file.exists() and entered.exists(), "renderer did not select its provider"
        identity = int(getattr(os, "pidfd_open")(int(pid_file.read_text())))
        if parent_exit:
            assert not ready.exists(), "provider did not block before readiness"
            assert not select.select([identity], [], [], 0)[0]
            exit_gate.write_text("exit")
            assert parent.wait(timeout=5) == 0
            assert select.select([identity], [], [], 5)[0], "blocked renderer survived parent loss"
            assert ready.with_name(ready.name + ".failure").read_text() == "parent-exited\n"
        else:
            deadline = time.monotonic() + 5
            while (
                not ready.exists() or ready.read_text() != "finished\n"
            ) and time.monotonic() < deadline:
                time.sleep(.01)
            assert parent.poll() is None, "control parent did not stay alive"
            assert ready.exists() and ready.read_text() == "finished\n", (
                "optional warning to full stderr prevented setup completion"
            )
            assert select.select([identity], [], [], 5)[0], "completed renderer stayed alive"
            assert "Launch setup trace unavailable" in log.read_text()
    finally:
        exit_gate.write_text("exit")
        if identity is not None:
            if not select.select([identity], [], [], 0)[0]:
                getattr(signal, "pidfd_send_signal")(identity, getattr(signal, "SIGKILL"))
            os.close(identity)
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=5)
        os.close(reader)
