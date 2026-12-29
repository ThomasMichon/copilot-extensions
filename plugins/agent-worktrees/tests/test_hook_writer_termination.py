"""The standalone Linux hook can release its own writer lease on termination."""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PROGRAM = """
import signal
import os
import runpy
import subprocess
import sys
import threading
import time
from pathlib import Path

scripts, suite, mode = sys.argv[1:]
sys.path.insert(0, scripts)
from hook_runtime import _follow_lease, _writer_identity

def existing(signum, frame):
    print("existing handler", flush=True)

signal.signal(signal.SIGTERM, existing if mode == "custom" else signal.SIG_DFL)
if mode == "fallback-registration":
    from nudge_status import _hook_runtime
    fallback = _hook_runtime()
    assert fallback._writer_identity() is not _writer_identity()
    _follow_lease = fallback._follow_lease

def confirm_lease():
    leases = list((Path(suite) / "footprint-writers").iterdir())
    assert len(leases) == 1 and leases[0].is_file()
    print("lease held", flush=True)

def acquire():
    if mode in {"during-registration", "fallback-registration"}:
        def interrupt(frame, event, result):
            if event == "call" and frame.f_code.co_name == "register_writer_release":
                sys.settrace(None)
                confirm_lease()
                signal.raise_signal(signal.SIGTERM)
        sys.settrace(interrupt)
    assert _follow_lease(Path(suite)) is True
    assert not mode.endswith("registration"), "pending termination should run after acquisition"
    confirm_lease()

def existing_fixture():
    acquire()
    if mode == "during-cleanup":
        unlink = Path.unlink
        def interrupt_unlink(path, *args, **kwargs):
            if path.parent.name == "footprint-writers":
                signal.raise_signal(signal.SIGTERM)
            return unlink(path, *args, **kwargs)
        Path.unlink = interrupt_unlink
    else:
        signal.raise_signal(signal.SIGTERM)
    return 0

if mode in {"guidance-child", "guidance-wait-failure", "guidance-late"}:
    import session_dynamic_guidance as dyn

    home = Path(suite).parent
    os.environ["COPILOT_HOME"] = str(home / ".copilot")
    os.environ.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    dyn._activation_states = lambda *a, **k: {"fixture-guidance": True}
    plugins = home / "plugins"
    writer = plugins / "fixture-guidance" / "scripts" / "write_session_guidance.py"
    writer.parent.mkdir(parents=True)
    pid_file = home / "writer.pid"
    proof_file = home / "writer-held-lease"
    duration = {"guidance-child": 5.0, "guidance-wait-failure": 1.0, "guidance-late": 4.0}[mode]
    writer.write_text(
        "import os, time\\nfrom pathlib import Path\\n"
        + f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\\n"
        + f"time.sleep({duration})\\n"
        + f"assert len(list(Path({str(Path(suite) / 'footprint-writers')!r}).iterdir())) == 1\\n"
        + f"Path({str(proof_file)!r}).write_text('lease present just before normal child exit')\\n"
    )
    raise_signal = signal.raise_signal
    child_pid = None

    def interrupt(*args, **kwargs):
        global child_pid
        until = time.monotonic() + 2.0
        while time.monotonic() < until:
            if pid_file.exists() and (raw := pid_file.read_text()):
                child_pid = int(raw)
                assert Path(f"/proc/{child_pid}").exists()
                raise_signal(signal.SIGTERM)
            time.sleep(0.01)
        raise AssertionError("real guidance writer did not start")

    def observe_signal(signum):
        if signal.getsignal(signum) is signal.SIG_DFL:
            assert child_pid is not None
            assert not Path(f"/proc/{child_pid}").exists()
            assert not list((Path(suite) / "footprint-writers").iterdir())
            if mode != "guidance-child":
                assert proof_file.read_text() == "lease present just before normal child exit"
            session_dir = home / ".copilot" / "session-state"
            assert not list(session_dir.glob("*.stg-*"))
            print("reaped guidance writer before signal exit", flush=True)
        return raise_signal(signum)

    def guidance_fixture():
        acquire()
        if mode == "guidance-late":
            never = threading.Event()
            threading.Thread(target=never.wait, daemon=False).start()
        dyn.materialize_dynamic_session_guidance(
            {"sessionId": "fixture-guidance", "cwd": str(home)},
            home=home, plugins_root=plugins,
            specs=(dyn.DynamicPluginSpec("fixture-guidance", False, 0.0,
                                        1.5 if mode == "guidance-child" else 0.6),),
            overall_deadline_s=2.0,
        )
        return 0

    dyn.as_completed = interrupt
    if mode in {"guidance-wait-failure", "guidance-late"}:
        def fail_first_wait(proc):
            try:
                proc.wait(timeout=0)
            except subprocess.TimeoutExpired:
                print("first writer wait unconfirmed", flush=True)
            else:
                raise AssertionError("fixture writer left before the injected wait failure")
        dyn._terminate_process_tree = fail_first_wait
    signal.raise_signal = observe_signal
    raise SystemExit(_writer_identity().run_with_linux_writer_shutdown(guidance_fixture))
elif mode == "before-dispatch":
    module = _writer_identity()

    def trace(frame, event, result):
        if event == "call" and frame.f_code is module._call_standalone_main.__code__:
            sys.settrace(None)
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, frame.f_back)
        return None

    sys.settrace(trace)
    raise SystemExit(module.run_with_linux_writer_shutdown(
        lambda: sys.exit("main must not run with a pending SIGTERM"),
    ))
elif mode in {"callback-entry", "normal-return", "active-thread", "after-restore", "wrapper-entry"}:
    script = Path(scripts) / "hook_client.py"
    unrelated = Path(suite) / "footprint-writers" / "unrelated"
    lease_inode = None
    lease_path = None
    closed = False
    returned = False
    raise_signal = signal.raise_signal
    close = os.close

    def observe_close(fd):
        global closed
        info = os.fstat(fd)
        owned = (info.st_dev, info.st_ino) == lease_inode
        close(fd)
        if owned:
            closed = True

    def observe_signal(signum):
        if signal.getsignal(signum) is signal.SIG_DFL:
            assert returned and closed and not lease_path.exists()
            assert unrelated.read_bytes() == b"unrelated"
            print("released before signal exit", flush=True)
        return raise_signal(signum)

    def trace(frame, event, result):
        global lease_inode, lease_path, returned
        if frame.f_code.co_name == "run_with_linux_writer_shutdown" and mode == "wrapper-entry":
            if event == "line" and returned:
                sys.settrace(None)
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, frame)
            return trace
        if frame.f_code.co_filename == str(script) and frame.f_code.co_name == "main":
            if event == "call":
                assert frame.f_globals["_RUNTIME"]._follow_lease(Path(suite)) is True
                confirm_lease()
                lease_path, = unrelated.parent.iterdir()
                info = lease_path.stat()
                lease_inode = (info.st_dev, info.st_ino)
                unrelated.write_bytes(b"unrelated")
                if mode == "active-thread":
                    ready = threading.Event()
                    never = threading.Event()
                    def worker():
                        ready.set()
                        never.wait()
                    threading.Thread(target=worker, daemon=False).start()
                    assert ready.wait(2)
            elif event == "return":
                assert result == 0
                returned = True
            return trace
        if (event == "call" and frame.f_code.co_name == "settle"
                and frame.f_globals.get("__name__") == "_aw_writer_identity"
                and mode in {"callback-entry", "active-thread"}):
            assert returned and lease_path.is_file()
            sys.settrace(None)
            signal.raise_signal(signal.SIGTERM)
        return None

    if mode == "after-restore":
        threading._register_atexit(lambda: signal.raise_signal(signal.SIGTERM))
    signal.raise_signal = observe_signal
    os.close = observe_close
    sys.argv = [str(script)]
    sys.settrace(trace)
    runpy.run_path(str(script), run_name="__main__")
else:
    raise SystemExit(_writer_identity().run_with_linux_writer_shutdown(existing_fixture))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SIGTERM and owner-only writer lease")
@pytest.mark.parametrize("mode", [
    "default", "during-registration", "fallback-registration", "during-cleanup", "custom",
    "callback-entry", "normal-return", "active-thread", "after-restore", "guidance-child",
    "wrapper-entry",
    "guidance-wait-failure", "guidance-late", "before-dispatch",
])
def test_linux_sigterm_settles_only_the_hook_lease(tmp_path: Path, mode: str) -> None:
    suite = tmp_path / ".copilot-extensions"
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", PROGRAM, str(SCRIPTS), str(suite), mode],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if mode == "before-dispatch":
        assert result.returncode == -signal.SIGTERM
        assert not result.stdout and not result.stderr
        return
    if mode in {"callback-entry", "normal-return", "active-thread", "after-restore", "wrapper-entry"}:
        assert result.returncode == (0 if mode == "normal-return" else -signal.SIGTERM), (
            result.stdout + result.stderr
        )
        assert result.stdout.splitlines() == (
            ["lease held"] if mode == "normal-return"
            else ["lease held", "released before signal exit"]
        )
        remaining = list((suite / "footprint-writers").iterdir())
        assert [path.name for path in remaining] == ["unrelated"]
        assert remaining[0].read_bytes() == b"unrelated"
        assert not result.stderr
        return
    if mode != "custom":
        assert result.returncode == -signal.SIGTERM, result.stdout + result.stderr
        expected = ["lease held"]
        if mode in {"guidance-wait-failure", "guidance-late"}:
            expected.append("first writer wait unconfirmed")
        if mode in {"guidance-child", "guidance-wait-failure", "guidance-late"}:
            expected.append("reaped guidance writer before signal exit")
        assert result.stdout.splitlines() == expected
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == ["lease held", "existing handler"]
    assert list((suite / "footprint-writers").iterdir()) == []
