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
from typing import IO, TextIO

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


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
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
    else:
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if callable(killpg):
            try:
                killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    killpg(proc.pid, sigkill)
                except OSError:
                    pass
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        pass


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
                _terminate_process_tree(proc)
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
                _terminate_process_tree(proc)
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
        if proc.poll() is None:
            _terminate_process_tree(proc)
        _join_readers(readers)
        raise

    _join_readers(readers)
    if rc != 0:
        message = f"[bootstrap] stage '{stage}' failed with exit code {rc}.\n"
        _write_stream(sys.stderr, message.encode("utf-8"))
        raise subprocess.CalledProcessError(rc, args)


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
