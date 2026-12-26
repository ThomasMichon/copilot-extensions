"""Execute a preflight checker in a pinned local Linux container, with no host mounts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

from agent_procutil import SyncProcessLaunchError
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
from update_driver.boot import kernel_boot_identity

from .attribution_recovery_proof import RecoveryRefusal
from .attribution_checker_checkout import checker_checkout, valid_checker_path
from .attribution_checker_custody import CheckerCleanupPending, abandoned_checker, checker_lease, settle_native
from .attribution_checker_executable import trusted_command

_INPUT_LIMIT = 4 * 1024 * 1024
_OWNER_LABEL = "org.copilot-extensions.attribution-checker"
_BOOTSTRAP = """\
import hashlib, json, os, shutil, signal, subprocess, sys
from pathlib import Path
signal.signal(signal.SIGALRM, lambda *_: sys.exit(124))
signal.alarm(65)
packet = json.loads(sys.stdin.buffer.readline())
root = Path.cwd()
runner_workspace = root / 'runner-workspace'
runner_workspace.mkdir()
checkout = root / 'checkout'
checkout.mkdir()
def git(*args, **kwargs):
    return subprocess.run(['git', *args], cwd=checkout, check=True, timeout=35, **kwargs)
git('init', '--quiet')
with subprocess.Popen(['git', 'index-pack', '--stdin'], cwd=checkout, stdin=subprocess.PIPE) as unpack:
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
checker = checkout / packet['checker']
assert not checker.is_symlink() and hashlib.sha256(checker.read_bytes()).hexdigest() == packet['digest']
event_path = root / 'event.json'
event_path.write_text(json.dumps(packet['event'], sort_keys=True), encoding='utf-8')
os.environ.update(GITHUB_ACTIONS='true', GITHUB_EVENT_NAME='pull_request', CI='true',
                  GITHUB_EVENT_PATH=str(event_path), GITHUB_WORKSPACE=str(runner_workspace),
                  GITHUB_SHA=packet['head'], GITHUB_REPOSITORY=packet['repo'],
                  GITEA_ACTIONS='true', GITEA_EVENT_NAME='pull_request',
                  GITEA_EVENT_PATH=str(event_path), GITEA_WORKSPACE=str(runner_workspace),
                  HEAD_SHA=packet['head'], BASE_SHA=packet['base'], REPO=packet['repo'],
                  GIT_HOST=packet['host'])
try:
    result = subprocess.run([sys.executable, '-I', '--', packet['checker']], cwd=checkout, timeout=20)
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)
"""


def docker_command(source_root: Path) -> str:
    return trusted_command("docker", source_root)


def _require_create_executable(docker: str) -> None:
    if not Path(docker).is_file():
        raise RecoveryRefusal("Local Docker executable is unavailable before checker creation; no PR write attempted")


def _docker_endpoint() -> str:
    return "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"


def _docker_env(scratch: Path) -> dict[str, str]:
    env = {key: str(scratch) for key in ("HOME", "USERPROFILE", "DOCKER_CONFIG", "TEMP", "TMP", "TMPDIR")}
    if os.name == "nt" and "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def _not_found(result: subprocess.CompletedProcess[Any], container: str) -> bool:
    return bool(result.returncode) and str(result.stderr).strip() in {
        f"Error: No such container: {container}", f"Error: No such object: {container}",
        f"Error response from daemon: No such container: {container}",
    }


def _remove_owned(
    call: Callable[..., subprocess.CompletedProcess[Any]], *, owner: str, name: str, container: str,
    creation_unconfirmed: bool = False,
) -> None:
    found = call(
        "container", "inspect", "--format", '{{.Id}} {{index .Config.Labels "' + _OWNER_LABEL + '"}}',
        container or name,
    )
    if _not_found(found, container or name):
        if creation_unconfirmed:
            raise CheckerCleanupPending(
                "Checker creation remains unconfirmed after name not-found; ownership receipt retained",
            )
        return
    match = re.fullmatch(r"([a-f0-9]{64}) ([a-f0-9]{32})", found.stdout.strip())
    if found.returncode or match is None or match[2] != owner or (container and match[1] != container):
        raise CheckerCleanupPending("Checker container identity or ownership could not be verified")
    removed = call("rm", "--force", match[1])
    if removed.returncode and not _not_found(removed, match[1]):
        raise CheckerCleanupPending("Checker container removal could not be verified")


def reclaim_checker(state_root: Path, source_root: Path, owner: str) -> None:
    with abandoned_checker(state_root, owner) as (lease, phase, container):
        if phase in ("unstarted", "preparing", "settled"):
            return
        docker = docker_command(source_root)

        def docker_call(*args: str) -> subprocess.CompletedProcess[Any]:
            current = replace(lease, boot=kernel_boot_identity())
            mutating = args[0] == "rm"
            current.record(phase=phase, container=container)
            try:
                result = current.run_native(lambda settled: run_caller_owned(
                    [docker, "--host", _docker_endpoint(), *args], cwd=lease.scratch,
                    env=_docker_env(lease.scratch), timeout=15, max_stdout_bytes=8192, max_stderr_bytes=8192,
                    on_settled=settled,
                ))
            except OwnedCleanupError as error:
                settle_native(error, lease.scratch, container or lease.container_name)
                current.native_settled()
                raise CheckerCleanupPending("Checker reclamation interrupted during native cleanup") from None
            finally:
                if not mutating and not current.native_pending:
                    lease.record(phase=phase, container=container)
            if mutating and result.returncode:
                lease.record(phase=phase, container=container)
            return result

        _remove_owned(
            docker_call, owner=owner, name=lease.container_name, container=container,
            creation_unconfirmed=phase == "creating",
        )
        lease.record(phase="settled")


def check_isolated(
    image: str, code: bytes, event: dict[str, Any], *,
    source_root: Path, head: str, base: str, host: str, checker_path: Path, state_root: Path,
) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RecoveryRefusal("Select an approved local Python image by its immutable sha256 image ID")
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
    endpoint = _docker_endpoint()
    with checker_lease(state_root) as lease:
        scratch = lease.scratch
        env = _docker_env(scratch)

        owner, name, container = lease.owner, lease.container_name, ""

        archive, packet_path = scratch / "source.pack", scratch / "checker-input"
        lease.record(phase="preparing")
        checker_checkout(source_root, head, base, checker_path, code, archive, lease=lease)
        with packet_path.open("wb") as payload, archive.open("rb") as source:
            payload.write(packet)
            shutil.copyfileobj(source, payload, length=1024 * 1024)

        def docker_call(
            *args: str, stdin_stream: BinaryIO | None = None, timeout: int = 15,
        ) -> subprocess.CompletedProcess[Any]:
            try:
                return lease.run_native(lambda settled: run_caller_owned(
                    [docker, "--host", endpoint, *args], stdin_stream=stdin_stream, cwd=scratch,
                    env=env, timeout=timeout, max_stdout_bytes=8192, max_stderr_bytes=8192,
                    on_settled=settled,
                ))
            except OwnedCleanupError as error:
                settle_native(error, scratch, container or name)
                lease.native_settled()
                raise RecoveryRefusal("Docker process cleanup was delayed") from None

        try:
            inspect = docker_call("image", "inspect", "--format", "{{.Os}} {{json .Config.Volumes}}", image)
        except CheckerCleanupPending:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            raise RecoveryRefusal("Local Docker checker sandbox is unavailable") from None
        if inspect.returncode or inspect.stdout.strip() not in ("linux null", "linux {}"):
            raise RecoveryRefusal("The selected image is not locally installed Linux Python without declared volumes")
        _require_create_executable(docker)

        def settle_container(*, creation_unconfirmed: bool = False) -> None:
            if lease.native_pending:
                raise CheckerCleanupPending("Checker native cleanup is unconfirmed; ownership retained")
            try:
                _remove_owned(
                    docker_call, owner=owner, name=name, container=container,
                    creation_unconfirmed=creation_unconfirmed,
                )
                lease.record(phase="settled")
            except CheckerCleanupPending:
                raise
            except (KeyboardInterrupt, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                raise CheckerCleanupPending("Checker container cleanup is unconfirmed; no PR write attempted") from None

        create_rejected = False
        try:
            lease.record(phase="creating")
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
                # With --pull=never, the daemon's exact missing-image rejection
                # happens before allocating a container. Other errors can be post-create.
                create_rejected = (
                    created.returncode != 0 and not candidate
                    and created.stderr.strip() == f"Error response from daemon: No such image: {image}"
                )
                raise OSError
            container = candidate
            lease.record(phase="starting", container=container)
            with packet_path.open("rb", buffering=0) as input_stream:
                run = docker_call("start", "--attach", "--interactive", container, stdin_stream=input_stream, timeout=75)
        except CheckerCleanupPending:
            raise
        except SyncProcessLaunchError:
            lease.native_settled()
            if container:
                settle_container()
            else:
                lease.record(phase="settled")
            raise RecoveryRefusal("Docker could not launch the checker command; no PR write attempted") from None
        except KeyboardInterrupt:
            settle_container(creation_unconfirmed=not container)
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            settle_container(creation_unconfirmed=not container and not create_rejected)
            message = (
                "Checker sandbox did not finish; no PR write attempted" if container else
                "Docker daemon rejected checker creation because its pinned image was missing; no PR write attempted"
                if create_rejected else
                "Checker container creation was not confirmed; no checker or PR write started"
            )
            raise RecoveryRefusal(message) from None
        settle_container()
        if run.returncode:
            raise RecoveryRefusal("The required CI attribution checker rejected the proposed description or could not run")
    return hashlib.sha256(code).hexdigest()
