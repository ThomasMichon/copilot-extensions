"""Cold Python entry for the experimental new-footprint bootstrap."""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import queue
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import IO, Any, TextIO

TOOLING_IDLE_TIMEOUT_S = 600.0
TOOLING_WALL_TIMEOUT_S = 1800.0
ONBOARDING_IDLE_TIMEOUT_S = 1800.0
ONBOARDING_WALL_TIMEOUT_S = 7200.0
_POLL_INTERVAL_S = 0.25
_READER_JOIN_TIMEOUT_S = 5.0
_FORWARDER_QUEUE_LIMIT = 64
_FORWARDER_FINISH_TIMEOUT_S = 0.75


class BootstrapStageTimeout(subprocess.TimeoutExpired):
    """Timeout naming the bootstrap stage and whether it stalled or hit its ceiling."""

    def __init__(
        self,
        cmd: tuple[str, ...],
        timeout: float,
        *,
        stage: str,
        reason: str,
        elapsed: float,
    ) -> None:
        super().__init__(cmd, timeout)
        self.stage = stage
        self.reason = reason
        self.elapsed = elapsed

    def __str__(self) -> str:
        if self.reason == "stalled":
            return (
                f"Bootstrap stage '{self.stage}' stalled with no output for "
                f"{self.timeout:.1f}s (elapsed {self.elapsed:.1f}s)"
            )
        return (
            f"Bootstrap stage '{self.stage}' exceeded its {self.timeout:.1f}s "
            f"wall-clock limit (elapsed {self.elapsed:.1f}s)"
        )


def _write_stream(stream: TextIO, chunk: bytes) -> None:
    if not chunk:
        return
    try:
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            buffer.write(chunk)
            buffer.flush()
        else:
            stream.write(chunk.decode("utf-8", errors="replace"))
            stream.flush()
    except (OSError, ValueError):
        # A closed or broken diagnostic stream must not mask the child outcome.
        pass


def _stream_fd(stream: TextIO) -> int | None:
    if not hasattr(stream, "fileno"):
        return None
    try:
        fd = stream.fileno()
    except (OSError, io.UnsupportedOperation, ValueError):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


class _BoundedStreamForwarder:
    """Forward chunks to a host stream without holding Python's BufferedWriter lock.

    When the target stream has a real OS file descriptor, writes go directly to
    ``os.write(fd, ...)`` (gated by cancellable ``selectors`` readiness on POSIX)
    so Python's buffered stdout/stderr lock is never held across a blocking pipe
    write and interpreter shutdown exits cleanly even if the pipe is unread.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._fd = _stream_fd(stream)
        if self._fd is not None:
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=_FORWARDER_QUEUE_LIMIT)
        self._stop = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _write_raw_fd(self, fd: int, chunk: bytes) -> None:
        view = memoryview(chunk)
        written = 0
        selector_cls = getattr(selectors, "PollSelector", selectors.SelectSelector)
        while written < len(view) and not self._stop.is_set():
            if sys.platform != "win32":
                try:
                    with selector_cls() as selector:
                        selector.register(fd, selectors.EVENT_WRITE)
                        ready = selector.select(timeout=0.1)
                except (OSError, ValueError):
                    return
                if not ready:
                    continue
            try:
                step = os.write(fd, view[written:])
            except OSError:
                return
            if step <= 0:
                return
            written += step

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            if self._fd is not None:
                self._write_raw_fd(self._fd, item)
            else:
                _write_stream(self._stream, item)

    def enqueue(self, chunk: bytes) -> None:
        if not chunk or self._closed:
            return
        while True:
            try:
                self._queue.put_nowait(chunk)
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    return

    def finish(self, *, timeout: float = _FORWARDER_FINISH_TIMEOUT_S) -> None:
        if self._closed:
            return
        self._closed = True
        while True:
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            self._stop.set()
            self._thread.join(timeout=0.25)


def _load_agent_procutil() -> Any:
    kit = Path(__file__).resolve().parents[2]
    procutil_src = str(kit / "libs" / "agent-procutil" / "src")
    if procutil_src not in sys.path:
        sys.path.insert(0, procutil_src)
    import agent_procutil

    return agent_procutil


def _windows_job_extended_limit_type() -> type[Any]:
    import ctypes
    from ctypes import wintypes

    class _BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimit),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    return _ExtendedLimit


def _observe_posix_unreaped(proc: subprocess.Popen[bytes]) -> Any:
    """Observe POSIX child exit without reaping so its PID/PGID stays kernel-pinned."""
    if sys.platform == "win32" or proc.returncode is not None:
        return None
    if sys.platform == "darwin":
        _load_agent_procutil()
        from agent_procutil.owned_process import _observe_unreaped

        return _observe_unreaped(proc)
    return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _posix_status_exit_code(status: Any) -> int:
    cld_exited = getattr(os, "CLD_EXITED", 1)
    if getattr(status, "si_code", None) == cld_exited:
        return int(getattr(status, "si_status", 1))
    sig = int(getattr(status, "si_status", 1))
    return -sig if sig > 0 else 1


class _ProcessScope:
    """Retain ownership of a child's process scope across leader exit.

    - Windows: child is created CREATE_SUSPENDED via agent_procutil and bound
      to a KILL_ON_JOB_CLOSE | BREAKAWAY_OK Job Object before resuming, so no
      startup-time worker can escape containment.
    - POSIX: child leads a fresh session/process group and stays unreaped via
      waitid(WNOWAIT) until after process-group termination, preventing PGID
      reuse from ever signaling an unrelated group.
    """

    def __init__(self, proc: subprocess.Popen[bytes], win_job: Any | None = None) -> None:
        self._proc = proc
        self._pgid: int | None = proc.pid if sys.platform != "win32" else None
        self._win_job: Any | None = win_job

    @classmethod
    def spawn(cls, args: tuple[str, ...]) -> tuple[subprocess.Popen[bytes], _ProcessScope]:
        if sys.platform == "win32":
            procutil = _load_agent_procutil()
            proc, win_job = procutil.spawn_sync_in_kill_on_close_job(
                list(args),
                require_job=True,
                allow_breakaway=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc, cls(proc, win_job=win_job)
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        return proc, cls(proc)

    def poll_exit_code_without_reap(self) -> int | None:
        """Return exit status without releasing POSIX PID/PGID custody."""
        if sys.platform == "win32":
            return self._proc.poll()
        if self._proc.returncode is not None:
            return self._proc.returncode
        status = _observe_posix_unreaped(self._proc)
        if status is None:
            return None
        return _posix_status_exit_code(status)

    def terminate(self) -> None:
        proc = self._proc
        if sys.platform == "win32":
            if self._win_job is not None:
                job = self._win_job
                self._win_job = None
                try:
                    job.terminate_and_wait(10.0)
                except Exception:
                    job.close()
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=10.0)
            except (OSError, subprocess.SubprocessError):
                pass
            return

        pgid = self._pgid
        self._pgid = None
        # Refuse to signal a numeric PGID if the leader was already reaped,
        # because the kernel may have reassigned that PGID to an unrelated group.
        if pgid is not None and proc.returncode is None:
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
            if callable(killpg):
                leader_exited = _observe_posix_unreaped(proc) is not None
                try:
                    killpg(pgid, signal.SIGTERM)
                except OSError:
                    pass
                grace_deadline = time.monotonic() + (0.2 if leader_exited else 2.0)
                while time.monotonic() < grace_deadline:
                    if not leader_exited and _observe_posix_unreaped(proc) is not None:
                        leader_exited = True
                        break
                    time.sleep(0.05)
                # Always escalate to SIGKILL while the unreaped leader still pins pgid,
                # so SIGTERM-ignoring descendants are terminated with zero PGID-reuse race.
                try:
                    killpg(pgid, sigkill)
                except OSError:
                    pass
        try:
            proc.wait(timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            pass

    def release_on_success(self) -> None:
        if sys.platform != "win32":
            self._pgid = None
            return
        if self._win_job is not None:
            import ctypes
            from ctypes import wintypes

            job = self._win_job
            self._win_job = None
            handle = job.handle
            if handle:
                kernel32 = ctypes.windll.kernel32
                kernel32.SetInformationJobObject.argtypes = [
                    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                ]
                kernel32.SetInformationJobObject.restype = wintypes.BOOL
                info_cls = _windows_job_extended_limit_type()
                info = info_cls()
                info.BasicLimitInformation.LimitFlags = 0
                try:
                    kernel32.SetInformationJobObject(
                        handle, 9, ctypes.byref(info), ctypes.sizeof(info),
                    )
                finally:
                    job.close()
            else:
                job.close()


def _drain_pipe(
    pipe: IO[bytes] | None,
    forwarder: _BoundedStreamForwarder,
    activity_lock: threading.Lock,
    last_activity: list[float],
) -> None:
    if pipe is None:
        return
    fd: int | None = None
    if hasattr(pipe, "fileno"):
        try:
            fd = pipe.fileno()
        except (OSError, io.UnsupportedOperation, ValueError):
            fd = None
    try:
        while True:
            try:
                chunk = os.read(fd, 4096) if fd is not None else pipe.read(4096)
            except OSError:
                break
            if not chunk:
                break
            with activity_lock:
                last_activity[0] = time.monotonic()
            forwarder.enqueue(chunk)
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _join_readers(readers: list[threading.Thread]) -> None:
    deadline = time.monotonic() + _READER_JOIN_TIMEOUT_S
    for reader in readers:
        remaining = max(0.0, deadline - time.monotonic())
        reader.join(timeout=remaining)


def run(
    *args: str,
    stage: str = "bootstrap",
    idle_timeout: float = TOOLING_IDLE_TIMEOUT_S,
    wall_timeout: float = TOOLING_WALL_TIMEOUT_S,
    poll_interval: float = _POLL_INTERVAL_S,
) -> None:
    out_forwarder = _BoundedStreamForwarder(sys.stdout)
    err_forwarder = _BoundedStreamForwarder(sys.stderr)
    err_forwarder.enqueue(f"[bootstrap] stage: {stage}\n".encode())
    proc, scope = _ProcessScope.spawn(args)
    saved_signals: dict[int, Any] = {}
    if sys.platform != "win32":
        def _handle_termination(signum: int, _frame: Any) -> None:
            raise SystemExit(128 + signum)

        for sig_name in ("SIGTERM", "SIGHUP"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    saved_signals[int(sig)] = signal.signal(sig, _handle_termination)
                except (OSError, ValueError):
                    pass
    started = time.monotonic()
    last_activity = [started]
    activity_lock = threading.Lock()
    readers = [
        threading.Thread(
            target=_drain_pipe,
            args=(proc.stdout, out_forwarder, activity_lock, last_activity),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_pipe,
            args=(proc.stderr, err_forwarder, activity_lock, last_activity),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()

    try:
        try:
            while True:
                rc = scope.poll_exit_code_without_reap()
                if rc is not None:
                    break
                now = time.monotonic()
                with activity_lock:
                    idle_for = now - last_activity[0]
                elapsed = now - started
                if idle_timeout > 0 and idle_for >= idle_timeout:
                    scope.terminate()
                    _join_readers(readers)
                    message = (
                        f"[bootstrap] stage '{stage}' stalled with no output for "
                        f"{idle_for:.1f}s (limit {idle_timeout:.1f}s, elapsed {elapsed:.1f}s); "
                        f"terminated child.\n"
                    )
                    err_forwarder.enqueue(message.encode("utf-8"))
                    out_forwarder.finish()
                    err_forwarder.finish()
                    raise BootstrapStageTimeout(
                        args, idle_timeout, stage=stage, reason="stalled", elapsed=elapsed,
                    )
                if wall_timeout > 0 and elapsed >= wall_timeout:
                    scope.terminate()
                    _join_readers(readers)
                    message = (
                        f"[bootstrap] stage '{stage}' exceeded the {wall_timeout:.1f}s "
                        f"wall-clock ceiling (elapsed {elapsed:.1f}s); terminated child.\n"
                    )
                    err_forwarder.enqueue(message.encode("utf-8"))
                    out_forwarder.finish()
                    err_forwarder.finish()
                    raise BootstrapStageTimeout(
                        args, wall_timeout, stage=stage, reason="wall-clock", elapsed=elapsed,
                    )
                next_wake = poll_interval
                if idle_timeout > 0:
                    next_wake = min(next_wake, max(0.01, idle_timeout - idle_for))
                if wall_timeout > 0:
                    next_wake = min(next_wake, max(0.01, wall_timeout - elapsed))
                if sys.platform == "win32":
                    try:
                        proc.wait(timeout=next_wake)
                    except subprocess.TimeoutExpired:
                        pass
                else:
                    time.sleep(next_wake)
        except BaseException:
            scope.terminate()
            _join_readers(readers)
            out_forwarder.finish()
            err_forwarder.finish()
            raise

        if rc != 0:
            # Settle any surviving descendant workers while POSIX PGID / Windows Job
            # custody is still held, before reaping and propagating the exit code.
            scope.terminate()
            _join_readers(readers)
            final_rc = proc.returncode if proc.returncode is not None else rc
            message = f"[bootstrap] stage '{stage}' failed with exit code {final_rc}.\n"
            err_forwarder.enqueue(message.encode("utf-8"))
            out_forwarder.finish()
            err_forwarder.finish()
            raise subprocess.CalledProcessError(final_rc, args)

        if proc.returncode is None:
            try:
                proc.wait(timeout=10.0)
            except (OSError, subprocess.SubprocessError):
                pass
        _join_readers(readers)
        out_forwarder.finish()
        err_forwarder.finish()
        scope.release_on_success()
    finally:
        for signum, previous in saved_signals.items():
            try:
                signal.signal(signum, previous)
            except (OSError, ValueError):
                pass


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--srcroot", type=Path, required=True)
    parser.add_argument("--repo")
    parser.add_argument("--knowledge-repo")
    parser.add_argument("--promoted-footprint")
    parser.add_argument("--feed-proxy")
    parser.add_argument("--toolchain-config")
    parser.add_argument("--stage", action="store_true")
    parser.add_argument("--clear-trial", action="store_true")
    args = parser.parse_args()
    root = args.root.absolute()
    if root != root.resolve() or root in (Path.home(), Path(root.anchor)):
        parser.error("refusing indirect or unscoped installation root")
    # Clear only an exclusively created trial under TEMP, never an adopted root.
    trial = root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith("ce-bootstrap-trial-")
    marker = root / ".bootstrap-trial.json"
    if args.clear_trial:
        if not trial or not marker.is_file() or marker.is_symlink() or json.loads(marker.read_bytes()) != str(root):
            parser.error("not a bootstrap-owned temporary trial")
        if (root / "apps").exists():
            parser.error("installed applications require owner-mediated retirement")
        if set(p.name for p in root.iterdir()) - {marker.name, "registry", "toolchain.conf", ".toolchain.conf.lock"}:
            parser.error("unexpected trial contents")
        shutil.rmtree(root)
        return
    if trial and not root.exists():
        root.mkdir(mode=0o700)
        marker.write_text(json.dumps(str(root)), encoding="utf-8")
    kit = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(kit / "worktree-manager" / "src"))
    from worktree_manager import toolchain_config

    selected_tc = Path(args.toolchain_config) if args.toolchain_config else None
    if selected_tc is None and args.repo:
        repo_path = Path(args.repo).expanduser()
        if repo_path.is_dir():
            candidate = repo_path / ".copilot-extensions" / "toolchain.conf"
            if candidate.is_file() or candidate.is_symlink():
                selected_tc = candidate
    uv = shutil.which("uv")
    if not uv:
        parser.error("uv is required")
    with tempfile.TemporaryDirectory(prefix="ce-onboard-") as raw:
        # Expand 8.3 short TEMP names (e.g. RUNNER~1) so every derived path agrees.
        work = Path(raw).resolve()
        # Validate and persist governed feed/mirror settings BEFORE any uv wheel fetch
        # so an extra index in user/system uv.toml cannot leak into driver tooling installs.
        if args.feed_proxy and selected_tc is not None:
            values = toolchain_config.read_configuration(selected_tc)
            existing_index = values.get("python_index_url")
            if existing_index and existing_index.rstrip("/") != args.feed_proxy.rstrip("/"):
                parser.error("explicit --feed-proxy conflicts with python_index_url in toolchain configuration")
            values["python_index_url"] = args.feed_proxy
            merged = work / "merged-toolchain.conf"
            merged.write_text(
                "schema=1\n" + "".join(f"{key}={val}\n" for key, val in values.items()),
                encoding="ascii",
            )
            toolchain_config.apply_configuration(merged, root=root)
        elif args.feed_proxy:
            generated = work / "feed-proxy-toolchain.conf"
            generated.write_text(f"schema=1\npython_index_url={args.feed_proxy}\n", encoding="ascii")
            toolchain_config.apply_configuration(generated, root=root)
        elif selected_tc is not None:
            toolchain_config.apply_configuration(selected_tc, root=root)
        env = work / "tooling"
        run(
            uv, "venv", "--python", sys.executable, str(env),
            stage="tooling-venv",
            idle_timeout=TOOLING_IDLE_TIMEOUT_S,
            wall_timeout=TOOLING_WALL_TIMEOUT_S,
        )
        py = str(env / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        run(
            sys.executable, "-I", "-B", str(kit / "tools/seasoned_uv.py"), "--registry-only",
            "--uv", uv, "--", "--python", py, "--only-binary", ":all:", "packaging>=25", "pyyaml>=6.0.3",
            stage="tooling-install",
            idle_timeout=TOOLING_IDLE_TIMEOUT_S,
            wall_timeout=TOOLING_WALL_TIMEOUT_S,
        )
        run(
            py, "-I", "-B", str(kit / "install/new-footprint/onboard.py"), *sys.argv[1:],
            "--workspace", str(work),
            stage="onboarding",
            idle_timeout=ONBOARDING_IDLE_TIMEOUT_S,
            wall_timeout=ONBOARDING_WALL_TIMEOUT_S,
        )


if __name__ == "__main__":
    try:
        main()
    except BootstrapStageTimeout:
        raise SystemExit(124) from None
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode or 1) from None
