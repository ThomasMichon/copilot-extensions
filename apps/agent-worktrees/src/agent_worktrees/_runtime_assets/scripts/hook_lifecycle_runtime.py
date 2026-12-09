"""Captured lifecycle subprocess transport; runtime selection stays caller-owned."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

Payload = dict[str, Any]


def admitted(kind: str, source_aware: bool, capabilities: object, *, preflight: bool) -> bool:
    """Require source support before sending a mutating lifecycle packet."""
    required = (
        {"session-start-source-v1"} if kind == "sessionStart" and source_aware
        else {"session-end-source-v1"} if kind == "sessionEnd"
        else set()
    )
    if kind == "sessionStart" and not preflight:
        required.add("session-lifecycle-v1")
    return not required or (
        isinstance(capabilities, list) and all(item in capabilities for item in required)
    )


def unavailable(kind: str) -> Payload | None:
    """Keep Windows warm-hook refusal diagnostic without spawning a fallback."""
    if os.name != "nt":
        return None
    message = (
        "Resident source-aware sessionStart is unavailable."
        if kind == "sessionStart" else "Resident native sessionEnd is unqualified here."
    )
    return {"_stderr": f"[agent-worktrees] {message}\n"}


def run_start(
    python: Path, payload: Payload, *, source_aware: bool, timeout: float,
    decision_timeout: float, python_arguments: list[str] | None = None,
) -> Payload | None:
    """Run current Start; ``None`` requests only the legacy packet fallback."""
    try:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = ""
        result = subprocess.run(
            [
                str(python),
                *(python_arguments or []),
                "-m",
                "agent_worktrees",
                "session-lifecycle",
                "--stdin",
                *(["--source-bound"] if source_aware else []),
                "--timeout-seconds",
                str(decision_timeout),
            ],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if source_aware:
            return {"_stderr": f"[agent-worktrees] Source-aware sessionStart failed: {exc}\n"}
        return {}
    if result.returncode != 0:
        if source_aware:
            return {"_stderr": (
                f"[agent-worktrees] Source-aware sessionStart failed ({result.returncode}); "
                "older lifecycle fallback refused.\n" + str(result.stderr or "")[-4096:]
            )}
        return None
    if result.stderr:
        sys.stderr.write(result.stderr)
    try:
        value = json.loads(result.stdout or "{}")
    except (TypeError, ValueError):
        if source_aware:
            return {"_stderr": "[agent-worktrees] Source-aware sessionStart returned invalid output.\n"}
        return None
    return value if isinstance(value, dict) else {}


def run_end(
    python: Path, payload: Payload, *, timeout: float, python_arguments: list[str] | None = None,
) -> Payload:
    """Run source-bound End without permitting an older parser downgrade."""
    try:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = ""
        result = subprocess.run(
            [
                str(python),
                *(python_arguments or []),
                "-m",
                "agent_worktrees",
                "deregister-session",
                "--stdin",
                "--source-bound",
            ],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"_stderr": f"[agent-worktrees] SessionEnd failed; closure is unconfirmed: {exc}\n"}
    if result.returncode:
        return {"_stderr": (
            f"[agent-worktrees] SessionEnd failed ({result.returncode}); closure is unconfirmed.\n"
            + str(result.stderr or "")[-4096:]
        )}
    if result.stderr:
        return {"_stderr": str(result.stderr)[-4096:]}
    return {}


def bootstrap_result(completed: subprocess.CompletedProcess[str]) -> Payload:
    """Preserve legacy bootstrap JSON/text output without lifecycle side effects."""
    result: Payload = {}
    stdout = (completed.stdout or "").strip()
    if stdout:
        try:
            value = json.loads(stdout)
        except (TypeError, ValueError):
            result["additionalContext"] = stdout
        else:
            if isinstance(value, dict):
                result.update(value)
            else:
                result["additionalContext"] = stdout
    if completed.stderr:
        result["_stderr"] = completed.stderr
    return result


def run_legacy_start(
    payload: Payload, scripts: Path, python: Path | None, runtime: Any, *,
    timeout: float, report_only: bool = False,
) -> Payload:
    """Run the shell lifecycle hooks an older selected runtime still expects."""
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        suffix = ".ps1"
        prefix = [shell, "-NoLogo", "-NoProfile", "-File"] if shell else []
    else:
        shell = shutil.which("bash")
        suffix = ".sh"
        prefix = [shell] if shell else []
    if not prefix:
        return {}
    specs = (
        ("project-hooks", ()),
        ("register-nudge", ("--side-effect-only",)),
        ("register-session", ("--side-effect-only",)),
        ("anchor-hygiene-check", ()),
        ("provision-check", ()),
    )
    encoded = json.dumps(payload, separators=(",", ":"))
    processes = []
    diagnostics = []
    environment = {**os.environ, "PYTHONPATH": ""}
    if python is not None and runtime is not None:
        runtime.configure_python_cache_environment(python, environment)
    group_kwargs: dict[str, Any] = (
        {"start_new_session": True}
        if os.name == "posix"
        else {
            "creationflags": getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            ) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        }
    )
    for name, extra in specs:
        if report_only and name != "provision-check":
            continue
        script = scripts / f"{name}{suffix}"
        if not script.is_file():
            continue
        if name == "provision-check":
            try:
                with script.open("rb") as stream:
                    header = stream.read(512)
            except OSError:
                header = b""
            if b"# Report-only compatibility contract: provision-status-v1" not in header:
                diagnostics.append("[agent-worktrees] Report-only provisioning status helper unavailable; no legacy provisioning attempted.\n")
                continue
        try:
            processes.append(
                subprocess.Popen(
                    [*prefix, str(script), *extra],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=environment,
                    **group_kwargs,
                )
            )
        except OSError:
            continue
    deadline = time.monotonic() + timeout
    result: Payload = {}
    for process in processes:
        try:
            stdout, stderr = process.communicate(
                encoded,
                timeout=max(0.1, deadline - time.monotonic()),
            )
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    getattr(os, "killpg")(getattr(os, "getpgid")(process.pid), getattr(signal, "SIGKILL"))
                else:
                    process.send_signal(getattr(signal, "CTRL_BREAK_EVENT"))
            except (OSError, ProcessLookupError):
                process.kill()
            try:
                stdout, stderr = process.communicate(timeout=0.25)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = "", ""
                if process.stdout:
                    process.stdout.close()
                if process.stderr:
                    process.stderr.close()
        if stderr:
            diagnostics.append(stderr)
        try:
            value = json.loads(stdout.strip() or "{}")
        except ValueError:
            if stdout:
                diagnostics.append(stdout)
            continue
        if isinstance(value, dict) and value.get("additionalContext"):
            result = value
    if diagnostics:
        result["_stderr"] = "".join(diagnostics)
    return result
