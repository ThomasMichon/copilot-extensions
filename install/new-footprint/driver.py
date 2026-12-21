"""Cold Python entry for the experimental new-footprint bootstrap."""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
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


class _ProcessScope:
    """Retain ownership of a child's process scope across leader exit."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._pgid: int | None = proc.pid if sys.platform != "win32" else None
        self._win_job: int | None = None
        if sys.platform == "win32":
            self._win_job = self._attach_windows_job(proc.pid)

    @staticmethod
    def _attach_windows_job(pid: int) -> int | None:
        if sys.platform != "win32":
            return None
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info_cls = _windows_job_extended_limit_type()
        info = info_cls()
        # KILL_ON_JOB_CLOSE (0x2000) | BREAKAWAY_OK (0x0800): allow durable daemons
        # to break away cleanly while terminating all onboarding workers on failure/timeout.
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x0800
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return None
        # PROCESS_SET_QUOTA (0x0100) | PROCESS_TERMINATE (0x0001)
        handle = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if not handle:
            kernel32.CloseHandle(job)
            return None
        try:
            if not kernel32.AssignProcessToJobObject(job, handle):
                kernel32.CloseHandle(job)
                return None
        finally:
            kernel32.CloseHandle(handle)
        return int(job)

    def _pgid_alive(self, pgid: int) -> bool:
        self._proc.poll()
        killpg = getattr(os, "killpg", None)
        if not callable(killpg):
            return False
        try:
            killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def _wait_pgid_empty(self, pgid: int, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if not self._pgid_alive(pgid):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._proc.poll() is None:
                try:
                    self._proc.wait(timeout=min(0.05, remaining))
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(min(0.05, remaining))

    def terminate(self) -> None:
        proc = self._proc
        if sys.platform == "win32":
            if self._win_job is not None:
                import ctypes
                from ctypes import wintypes

                job = self._win_job
                self._win_job = None
                kernel32 = ctypes.windll.kernel32
                kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
                kernel32.TerminateJobObject.restype = wintypes.BOOL
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                try:
                    kernel32.TerminateJobObject(job, 1)
                finally:
                    kernel32.CloseHandle(job)
            if proc.poll() is None:
                taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
                try:
                    subprocess.run(
                        [str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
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
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if pgid is not None and callable(killpg):
            if self._pgid_alive(pgid):
                try:
                    killpg(pgid, signal.SIGTERM)
                except OSError:
                    pass
                if not self._wait_pgid_empty(pgid, 2.0):
                    try:
                        killpg(pgid, sigkill)
                    except OSError:
                        pass
                    self._wait_pgid_empty(pgid, 5.0)
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            pass

    def release_on_success(self) -> None:
        if sys.platform == "win32" and self._win_job is not None:
            import ctypes
            from ctypes import wintypes

            job = self._win_job
            self._win_job = None
            kernel32 = ctypes.windll.kernel32
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            info_cls = _windows_job_extended_limit_type()
            info = info_cls()
            info.BasicLimitInformation.LimitFlags = 0
            try:
                kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            finally:
                kernel32.CloseHandle(job)


def _drain_pipe(
    pipe: IO[bytes] | None,
    target: TextIO,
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
            _write_stream(target, chunk)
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
    _write_stream(sys.stderr, f"[bootstrap] stage: {stage}\n".encode())
    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **popen_kwargs)  # type: ignore[call-overload]
    scope = _ProcessScope(proc)
    started = time.monotonic()
    last_activity = [started]
    activity_lock = threading.Lock()
    readers = [
        threading.Thread(
            target=_drain_pipe,
            args=(proc.stdout, sys.stdout, activity_lock, last_activity),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_pipe,
            args=(proc.stderr, sys.stderr, activity_lock, last_activity),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()

    try:
        while True:
            rc = proc.poll()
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
                _write_stream(sys.stderr, message.encode("utf-8"))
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
                _write_stream(sys.stderr, message.encode("utf-8"))
                raise BootstrapStageTimeout(
                    args, wall_timeout, stage=stage, reason="wall-clock", elapsed=elapsed,
                )
            next_wake = poll_interval
            if idle_timeout > 0:
                next_wake = min(next_wake, max(0.01, idle_timeout - idle_for))
            if wall_timeout > 0:
                next_wake = min(next_wake, max(0.01, wall_timeout - elapsed))
            try:
                proc.wait(timeout=next_wake)
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        scope.terminate()
        _join_readers(readers)
        raise

    if rc != 0:
        # Settle any surviving descendant workers before returning failure so a
        # failing onboarding wrapper cannot leave mutations running in the background.
        scope.terminate()
        _join_readers(readers)
        message = f"[bootstrap] stage '{stage}' failed with exit code {rc}.\n"
        _write_stream(sys.stderr, message.encode("utf-8"))
        raise subprocess.CalledProcessError(rc, args)

    _join_readers(readers)
    scope.release_on_success()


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
