"""Execute a preflight checker in a pinned local Linux container, with no host mounts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from .attribution_recovery_proof import RecoveryRefusal
from .attribution_checker_checkout import checker_checkout, valid_checker_path
from .attribution_checker_executable import trusted_command

_INPUT_LIMIT = 4 * 1024 * 1024
_PENDING_CLEANUP: list[tuple[OwnedCleanupError, str]] = []
_OWNER_LABEL = "org.copilot-extensions.attribution-checker"
_BOOTSTRAP = """\
import hashlib, json, os, shutil, signal, subprocess, sys
from pathlib import Path
signal.signal(signal.SIGALRM, lambda *_: sys.exit(124))
signal.alarm(65)
packet = json.loads(sys.stdin.buffer.readline())
workspace = Path('/tmp/workspace')
workspace.mkdir()
def git(*args, **kwargs):
    return subprocess.run(['git', *args], cwd=workspace, check=True, timeout=35, **kwargs)
git('init', '--quiet')
with subprocess.Popen(['git', 'index-pack', '--stdin'], cwd=workspace, stdin=subprocess.PIPE) as unpack:
    try:
        shutil.copyfileobj(sys.stdin.buffer, unpack.stdin, length=1024 * 1024)
        unpack.stdin.close()
        if unpack.wait(timeout=35):
            sys.exit(1)
    finally:
        if unpack.poll() is None:
            unpack.kill()
git('checkout', '--quiet', '--detach', packet['head'])
git('cat-file', '-e', packet['base'] + '^{commit}')
checker = workspace / packet['checker']
assert not checker.is_symlink() and hashlib.sha256(checker.read_bytes()).hexdigest() == packet['digest']
event_path = Path('/tmp/event.json')
event_path.write_text(json.dumps(packet['event']), encoding='utf-8')
os.environ.update(GITHUB_ACTIONS='true', GITHUB_EVENT_NAME='pull_request', CI='true',
                  GITHUB_EVENT_PATH=str(event_path), GITHUB_WORKSPACE=str(workspace),
                  GITHUB_SHA=packet['head'], GITHUB_REPOSITORY=packet['repo'],
                  GITEA_ACTIONS='true', GITEA_EVENT_NAME='pull_request',
                  GITEA_EVENT_PATH=str(event_path), GITEA_WORKSPACE=str(workspace),
                  HEAD_SHA=packet['head'], BASE_SHA=packet['base'], REPO=packet['repo'],
                  GIT_HOST=packet['host'])
try:
    result = subprocess.run([sys.executable, '-I', packet['checker']], cwd=workspace, timeout=20)
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)
"""


class CheckerCleanupPending(RecoveryRefusal):
    """The exact native process has not settled; no Docker recovery call may follow."""


def docker_command(source_root: Path) -> str:
    return trusted_command("docker", source_root)


def check_isolated(
    image: str, code: bytes, event: dict[str, Any], *,
    source_root: Path, head: str, base: str, host: str, checker_path: Path,
) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RecoveryRefusal("Select an approved local Python image by its immutable sha256 image ID")
    if _PENDING_CLEANUP:
        raise CheckerCleanupPending("A previous checker process has unconfirmed cleanup; no Docker call attempted")
    docker = docker_command(source_root)
    if not valid_checker_path(checker_path):
        raise RecoveryRefusal("Invalid repository-relative checker path")
    packet = json.dumps({
        "event": event, "head": head, "checker": checker_path.as_posix(),
        "repo": event.get("repository", {}).get("full_name", ""), "base": base, "host": host,
        "digest": hashlib.sha256(code).hexdigest(),
    }).encode() + b"\n"
    if len(packet) > _INPUT_LIMIT:
        raise RecoveryRefusal("Proposed CI event exceeds the checker sandbox input limit")
    endpoint = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    with tempfile.TemporaryDirectory(prefix="pr-checker-docker-") as directory:
        env = {key: directory for key in ("HOME", "USERPROFILE", "DOCKER_CONFIG", "TEMP", "TMP", "TMPDIR")}
        if os.name == "nt" and "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]

        owner = uuid.uuid4().hex
        name, container = f"pr-checker-{owner}", ""

        scratch = Path(directory)
        archive, packet_path = scratch / "source.pack", scratch / "checker-input"
        checker_checkout(source_root, head, base, checker_path, code, archive)
        with packet_path.open("wb") as payload, archive.open("rb") as source:
            payload.write(packet)
            shutil.copyfileobj(source, payload, length=1024 * 1024)

        def docker_call(
            *args: str, stdin_stream: BinaryIO | None = None, timeout: int = 15,
        ) -> subprocess.CompletedProcess[Any]:
            try:
                return run_caller_owned(
                    [docker, "--host", endpoint, *args], stdin_stream=stdin_stream, cwd=scratch,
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
                "--pids-limit", "32", "--memory", "768m", "--cpus", "1",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=576m,mode=1777",
                "--workdir", "/tmp", "--env", "HOME=/tmp", "--entrypoint", "python3",
                "--interactive", image, "-I", "-c", _BOOTSTRAP,
            )
            candidate = created.stdout.strip()
            if created.returncode or not re.fullmatch(r"[a-f0-9]{64}", candidate):
                raise OSError
            container = candidate
            with packet_path.open("rb", buffering=0) as input_stream:
                run = docker_call("start", "--attach", "--interactive", container, stdin_stream=input_stream, timeout=75)
        except CheckerCleanupPending:
            raise
        except KeyboardInterrupt:
            settle_container()
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            settle_container()
            message = (
                "Checker sandbox did not finish; no PR write attempted" if container else
                "Checker container creation was not confirmed; no checker or PR write started"
            )
            raise RecoveryRefusal(message) from None
        if run.returncode:
            settle_container()
            raise RecoveryRefusal("The required CI attribution checker rejected the proposed description or could not run")
    return hashlib.sha256(code).hexdigest()
