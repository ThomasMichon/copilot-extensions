"""Execute a preflight checker in a pinned local Linux container, with no host mounts."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from .attribution_recovery_proof import RecoveryRefusal

_INPUT_LIMIT = 4 * 1024 * 1024
_PENDING_CLEANUP: list[tuple[OwnedCleanupError, str]] = []
_OWNER_LABEL = "org.copilot-extensions.attribution-checker"
_BOOTSTRAP = """\
import base64, json, os, signal, subprocess, sys
from pathlib import Path
signal.signal(signal.SIGALRM, lambda *_: sys.exit(124))
signal.alarm(25)
packet = json.load(sys.stdin)
Path('checker.py').write_bytes(base64.b64decode(packet['code'], validate=True))
Path('event.json').write_text(json.dumps(packet['event']), encoding='utf-8')
os.environ['GITHUB_EVENT_PATH'] = str(Path('event.json').resolve())
try:
    result = subprocess.run([sys.executable, '-I', 'checker.py'], timeout=20)
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)
"""


class CheckerCleanupPending(RecoveryRefusal):
    """The exact native process has not settled; no Docker recovery call may follow."""


def docker_command(source_root: Path) -> str:
    name = "docker.exe" if os.name == "nt" else "docker"
    for entry in os.get_exec_path():
        parent = Path(entry.strip('"'))
        if not parent.is_absolute() or parent.is_relative_to(source_root):
            continue
        try:
            if parent.resolve(strict=True).is_relative_to(source_root):
                continue
            candidate = (parent / name).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not candidate.is_relative_to(source_root) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RecoveryRefusal("Recovery requires a local Docker executable from outside the source checkout")


def check_isolated(image: str, code: bytes, event: dict[str, Any], *, source_root: Path) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RecoveryRefusal("Select an approved local Python image by its immutable sha256 image ID")
    if _PENDING_CLEANUP:
        raise CheckerCleanupPending("A previous checker process has unconfirmed cleanup; no Docker call attempted")
    docker = docker_command(source_root)
    packet = json.dumps({"code": base64.b64encode(code).decode("ascii"), "event": event})
    if len(packet) > _INPUT_LIMIT:
        raise RecoveryRefusal("Proposed CI event exceeds the checker sandbox input limit")
    endpoint = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    with tempfile.TemporaryDirectory(prefix="pr-checker-docker-") as directory:
        env = {key: directory for key in ("HOME", "USERPROFILE", "DOCKER_CONFIG", "TEMP", "TMP", "TMPDIR")}
        if os.name == "nt" and "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]

        owner = uuid.uuid4().hex
        name, container = f"pr-checker-{owner}", ""

        def docker_call(*args: str, input_text: str | None = None, timeout: int = 15) -> subprocess.CompletedProcess[Any]:
            try:
                return run_caller_owned(
                    [docker, "--host", endpoint, *args], input_text=input_text, cwd=Path(directory),
                    env=env, timeout=timeout, max_stdout_bytes=8192, max_stderr_bytes=8192,
                )
            except OwnedCleanupError as error:
                try:
                    error.retry_cleanup(deadline=time.monotonic() + 3)
                except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                    _PENDING_CLEANUP.append((error, container or name))
                    raise CheckerCleanupPending(
                        "Checker process cleanup remains unconfirmed; no further Docker call or PR write attempted",
                    ) from None
                raise RecoveryRefusal("Docker process cleanup was delayed") from None

        try:
            inspect = docker_call("image", "inspect", "--format", "{{.Os}} {{json .Config.Volumes}}", image)
        except CheckerCleanupPending:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            raise RecoveryRefusal("Local Docker checker sandbox is unavailable") from None
        if inspect.returncode or inspect.stdout.strip() not in ("linux null", "linux {}"):
            raise RecoveryRefusal("The selected image is not locally installed Linux Python without declared volumes")
        def remove_owned() -> None:
            found = docker_call(
                "container", "inspect", "--format", '{{.Id}} {{index .Config.Labels "' + _OWNER_LABEL + '"}}',
                container or name,
            )
            if found.returncode and "No such" in found.stderr:
                return
            match = re.fullmatch(r"([a-f0-9]{64}) ([a-f0-9]{32})", found.stdout.strip())
            if found.returncode or match is None or match[2] != owner or (container and match[1] != container):
                raise OSError("Container identity or ownership could not be verified")
            removed = docker_call("rm", "--force", match[1])
            if removed.returncode and "No such container" not in removed.stderr:
                raise OSError("Container removal could not be verified")

        def settle_container() -> None:
            try:
                remove_owned()
            except CheckerCleanupPending:
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                raise RecoveryRefusal("Checker container cleanup is unconfirmed; no PR write attempted") from None

        try:
            created = docker_call(
                "create", "--rm", "--pull=never", "--name", name,
                "--label", f"{_OWNER_LABEL}={owner}",
                "--network=none", "--read-only", "--cap-drop=ALL", "--log-driver=none", "--no-healthcheck",
                "--security-opt=no-new-privileges", "--user", "65534:65534",
                "--pids-limit", "32", "--memory", "128m", "--cpus", "1",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=8m,mode=1777",
                "--workdir", "/tmp", "--env", "HOME=/tmp", "--entrypoint", "python3",
                "--interactive", image, "-I", "-c", _BOOTSTRAP,
            )
            candidate = created.stdout.strip()
            if created.returncode or not re.fullmatch(r"[a-f0-9]{64}", candidate):
                raise OSError
            container = candidate
        except CheckerCleanupPending:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            settle_container()
            raise RecoveryRefusal("Checker container creation was not confirmed; no checker or PR write started") from None
        try:
            run = docker_call("start", "--attach", "--interactive", container, input_text=packet, timeout=30)
        except CheckerCleanupPending:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            settle_container()
            raise RecoveryRefusal("Checker sandbox did not finish; no PR write attempted") from None
        if run.returncode:
            settle_container()
            raise RecoveryRefusal("The required CI attribution checker rejected the proposed description or could not run")
    return hashlib.sha256(code).hexdigest()
